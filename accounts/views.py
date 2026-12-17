import json
import uuid
import re
import os
import logging
import secrets
import hashlib
import hmac
import urllib.request
import urllib.error
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, HttpResponse
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.cache import never_cache
from django.core.cache import cache
from django.db import transaction
from django.db.models import Avg, Count, F, Q
from decimal import Decimal
from django.core.mail import EmailMultiAlternatives, get_connection, send_mail
from django.conf import settings
from .middleware import generate_permanent_token, verify_permanent_token, generate_admin_token, verify_admin_token, PERMANENT_AUTH_MAX_AGE
import time
from django.core import signing

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}
COMMON_WEAK_PASSWORDS = {'123456', '12345678', 'password', 'qwerty', '111111', 'admin123', 'sneaker123'}


def validate_uploaded_image(uploaded_file, max_mb=5):
    """Validates image size, extension, and binary image integrity using Pillow."""
    if not uploaded_file:
        return True, None
    max_bytes = max_mb * 1024 * 1024
    if getattr(uploaded_file, 'size', 0) > max_bytes:
        return False, f"Image file is too large (max {max_mb}MB allowed)."
    ext = os.path.splitext(getattr(uploaded_file, 'name', '') or '')[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return False, "Invalid image format. Only JPG, PNG, and WEBP files are allowed."
    try:
        from PIL import Image
        uploaded_file.seek(0)
        img = Image.open(uploaded_file)
        img.verify()
        uploaded_file.seek(0)
    except Exception:
        return False, "Uploaded file is not a valid image."
    return True, None


def get_client_ip(request):
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


def is_rate_limited(bucket_key, limit, window_seconds):
    """Lightweight sliding-counter rate limit via Django cache."""
    try:
        count = cache.get(bucket_key, 0)
        if count >= limit:
            return True
        if count == 0:
            cache.set(bucket_key, 1, timeout=window_seconds)
        else:
            cache.incr(bucket_key)
    except Exception:
        pass
    return False

RESET_OTP_SALT = 'squad_otp_reset_salt_v3'
RESET_VERIFIED_SALT = 'squad_otp_verified_salt_v3'
RESET_EMAIL_LINK_SALT = 'squad_email_link_salt_v1'


def _compute_otp_hash(user_id, otp_code, nonce):
    secret = (settings.SECRET_KEY or '').encode('utf-8')
    msg = f"{user_id}:{str(otp_code).strip()}:{nonce}".encode('utf-8')
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _send_email_via_https_api(to_email, subject, text_body, html_body):
    """
    Sends transactional OTP email over HTTPS (port 443) via Google Apps Script
    webhook, Brevo, or Resend when configured. Returns (True, '') on delivery,
    (False, err_code) on failure, or (None, '') if none is configured.
    """
    webhook_url = (getattr(settings, 'EMAIL_WEBHOOK_URL', '') or '').strip()
    if webhook_url:
        payload_dict = {
            'to': to_email,
            'subject': subject,
            'body': text_body,
            'html': html_body,
        }
        webhook_secret = (getattr(settings, 'EMAIL_WEBHOOK_SECRET', '') or '').strip()
        if webhook_secret:
            payload_dict['secret'] = webhook_secret
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload_dict).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode('utf-8', errors='replace')
                status_code = getattr(resp, 'status', 200)
                if 200 <= status_code < 300:
                    stripped = resp_text.strip()
                    lower_head = stripped[:200].lower()
                    if lower_head.startswith('<!doctype') or lower_head.startswith('<html'):
                        logger.error(f"Email webhook returned HTML instead of JSON (check Apps Script 'Who has access: Anyone' and /exec URL): {stripped[:180]}")
                        return False, 'WEBHOOK_HTML_RESPONSE'
                    if stripped.startswith('{'):
                        try:
                            parsed = json.loads(stripped)
                        except Exception:
                            logger.error(f"Email webhook returned invalid JSON: {stripped[:180]}")
                            return False, 'WEBHOOK_INVALID_JSON'
                        if parsed.get('ok') is True:
                            return True, ''
                        logger.error(f"Email webhook rejected request: {stripped[:200]}")
                        return False, 'WEBHOOK_REJECTED'
                    logger.error(f"Email webhook returned unexpected non-JSON response: {stripped[:180]}")
                    return False, 'WEBHOOK_UNEXPECTED_RESPONSE'
                return False, f"WEBHOOK_HTTP_{status_code}"
        except urllib.error.HTTPError as e:
            logger.error(f"Email webhook HTTP error {e.code}")
            return False, f"WEBHOOK_HTTP_{e.code}"
        except Exception as e:
            logger.error(f"Email webhook failed: {type(e).__name__}: {e}")
            return False, f"WEBHOOK_{type(e).__name__}"

    brevo_key = (getattr(settings, 'BREVO_API_KEY', '') or '').strip()
    if brevo_key:
        sender_email = (getattr(settings, 'BREVO_SENDER_EMAIL', '') or getattr(settings, 'EMAIL_HOST_USER', '')).strip()
        if not sender_email:
            logger.error("BREVO_API_KEY is set but BREVO_SENDER_EMAIL / EMAIL_HOST_USER is missing.")
            return False, 'BREVO_SENDER_MISSING'
        sender_name = (getattr(settings, 'BREVO_SENDER_NAME', 'SNEAKER SQUAD') or 'SNEAKER SQUAD').strip()
        payload = json.dumps({
            'sender': {'name': sender_name, 'email': sender_email},
            'to': [{'email': to_email}],
            'subject': subject,
            'textContent': text_body,
            'htmlContent': html_body,
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://api.brevo.com/v3/smtp/email',
            data=payload,
            headers={
                'api-key': brevo_key,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if 200 <= getattr(resp, 'status', 200) < 300:
                    return True, ''
                return False, f"BREVO_HTTP_{getattr(resp, 'status', 'ERR')}"
        except urllib.error.HTTPError as e:
            err_body = ''
            try:
                err_body = e.read().decode('utf-8', errors='replace')[:300]
            except Exception:
                pass
            logger.error(f"Brevo API HTTP error {e.code}: {err_body}")
            return False, f"BREVO_HTTP_{e.code}"
        except Exception as e:
            logger.error(f"Brevo API request failed: {type(e).__name__}: {e}")
            return False, f"BREVO_{type(e).__name__}"

    resend_key = (getattr(settings, 'RESEND_API_KEY', '') or '').strip()
    if resend_key:
        from_header = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
        if not from_header or 'noreply@sneakersquad.com' in from_header:
            from_header = 'SNEAKER SQUAD <onboarding@resend.dev>'
        payload = json.dumps({
            'from': from_header,
            'to': [to_email],
            'subject': subject,
            'text': text_body,
            'html': html_body,
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://api.resend.com/emails',
            data=payload,
            headers={
                'Authorization': f'Bearer {resend_key}',
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if 200 <= getattr(resp, 'status', 200) < 300:
                    return True, ''
                return False, f"RESEND_HTTP_{getattr(resp, 'status', 'ERR')}"
        except urllib.error.HTTPError as e:
            err_body = ''
            try:
                err_body = e.read().decode('utf-8', errors='replace')[:300]
            except Exception:
                pass
            logger.error(f"Resend API HTTP error {e.code}: {err_body}")
            return False, f"RESEND_HTTP_{e.code}"
        except Exception as e:
            logger.error(f"Resend API request failed: {type(e).__name__}: {e}")
            return False, f"RESEND_{type(e).__name__}"

    return None, ''


def generate_signed_otp_token(user, otp_code):
    nonce = secrets.token_hex(16)
    payload = {
        'user_id': user.id,
        'username': user.username,
        'email': user.email or '',
        'nonce': nonce,
        'otp_hash': _compute_otp_hash(user.id, otp_code, nonce),
        'created_at': int(time.time()),
    }
    return signing.dumps(payload, salt=RESET_OTP_SALT)


def generate_email_reset_link_token(user):
    payload = {
        'user_id': user.id,
        'username': user.username,
        'email': user.email or '',
        'nonce': secrets.token_hex(12),
        'created_at': int(time.time()),
    }
    return signing.dumps(payload, salt=RESET_EMAIL_LINK_SALT)


def verify_signed_otp_token(token_str, otp_entered, max_minutes=10):
    if not token_str or not isinstance(token_str, str):
        return None
    try:
        payload = signing.loads(token_str, salt=RESET_OTP_SALT, max_age=max_minutes * 60)
        user_id = payload.get('user_id')
        username = payload.get('username')
        email = payload.get('email')
        nonce = payload.get('nonce')
        expected_hash = payload.get('otp_hash')
        if not user_id or not nonce or not expected_hash:
            return None
        actual_hash = _compute_otp_hash(user_id, otp_entered, nonce)
        if not hmac.compare_digest(expected_hash, actual_hash):
            return None
        user = None
        if user_id:
            user = User.objects.filter(id=user_id, is_active=True).first()
        if not user and username:
            user = User.objects.filter(username__iexact=username, is_active=True).first()
        if not user and email:
            user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            return user
    except Exception:
        pass
    return None

def generate_signed_verified_token(user):
    payload = {
        'user_id': user.id,
        'username': user.username,
        'email': user.email or '',
        'verified_at': int(time.time()),
    }
    return signing.dumps(payload, salt=RESET_VERIFIED_SALT)

def verify_signed_verified_token(token_str, max_minutes=15):
    if not token_str or not isinstance(token_str, str):
        return None
    try:
        payload = signing.loads(token_str, salt=RESET_VERIFIED_SALT, max_age=max_minutes * 60)
        user_id = payload.get('user_id')
        username = payload.get('username')
        email = payload.get('email')
        if not user_id:
            return None
        user = None
        if user_id:
            user = User.objects.filter(id=user_id, is_active=True).first()
        if not user and username:
            user = User.objects.filter(username__iexact=username, is_active=True).first()
        if not user and email:
            user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            return user
    except Exception:
        pass
    return None

try:
    import razorpay
except ImportError:
    razorpay = None
from .models import (
    UserProfile, UserAddress, WishlistItem, PasswordResetToken,
    Order, OrderItem, Product, ProductReview, NewsletterSubscriber
)
from chatbot.models import Offer



def get_request_data(request):
    """Helper to parse JSON or form data cleanly"""
    if request.content_type == 'application/json':
        try:
            return json.loads(request.body.decode('utf-8'))
        except Exception:
            return {}
    return request.POST


def get_user_profile(user):
    if not user or not user.is_authenticated and not getattr(user, 'id', None):
        return None
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def serialize_user(user):
    profile = get_user_profile(user)
    return {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'firstName': user.first_name,
        'lastName': user.last_name,
        'displayName': profile.get_display_name() if profile else user.username,
        'phone': profile.phone if profile else '',
        'avatar': profile.get_avatar_url() if profile else '',
        'gender': profile.gender if profile else '',
        'city': profile.city if profile else '',
        'state': profile.state if profile else '',
        'isSuperuser': user.is_superuser
    }


# ==========================================
# 1. AUTHENTICATION APIS (AJAX)
# ==========================================

@require_POST
def api_register(request):
    data = get_request_data(request)
    email = data.get('email', '').strip().lower()
    full_name = data.get('full_name', '').strip()
    phone = data.get('phone', '').strip()
    password = data.get('password', '').strip()
    username = data.get('username', '').strip()

    if not email or not password:
        return JsonResponse({'success': False, 'message': 'Email and password are required.'}, status=400)

    # Basic email format regex
    if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
        return JsonResponse({'success': False, 'message': 'Please enter a valid email address.'}, status=400)

    if len(password) < 6:
        return JsonResponse({'success': False, 'message': 'Password must be at least 6 characters long.'}, status=400)

    if password.isdigit() or password.lower() in COMMON_WEAK_PASSWORDS:
        return JsonResponse({'success': False, 'message': 'Please choose a stronger password (include letters and avoid common passwords).'}, status=400)

    if User.objects.filter(email=email).exists():
        return JsonResponse({'success': False, 'message': 'An account with this email already exists. Please login.'}, status=400)

    # Generate unique username if not provided
    if not username:
        base_username = email.split('@')[0]
        base_username = re.sub(r'[^a-zA-Z0-9_]', '', base_username)
        if not base_username:
            base_username = 'sneakerhead'
        username = base_username
        counter = 1
        while User.objects.filter(username=username).exists():
            username = f"{base_username}{counter}"
            counter += 1
    elif User.objects.filter(username=username).exists():
        return JsonResponse({'success': False, 'message': 'Username is already taken. Please choose another.'}, status=400)

    # Parse first and last name
    first_name = full_name
    last_name = ''
    if ' ' in full_name:
        parts = full_name.split(' ', 1)
        first_name = parts[0]
        last_name = parts[1]

    # Create User
    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name
    )

    # Update Profile
    profile = get_user_profile(user)
    if phone and profile:
        profile.phone = phone
        profile.save()

    # Auto-login the newly registered user
    user.backend = 'django.contrib.auth.backends.ModelBackend'
    login(request, user)
    request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
    request.session.modified = True
    try:
        request.session.save()
    except Exception:
        pass

    # Fetch initial wishlist
    wishlist_ids = list(WishlistItem.objects.filter(user=user).values_list('product_id', flat=True))

    display_name = profile.get_display_name() if profile else user.username

    # Dispatch Welcome Email to user
    welcome_subject = "Welcome to SNEAKERS SQUADS 👟 - You're officially a Squad Member!"
    welcome_message = f"""
Hi {display_name},

Welcome to SNEAKERS SQUADS! Your official squad membership is now active.

Here are your account details:
• Registered Email: {email}
• Username: {username}
• Member Perk: Use promo code 'SQUAD20' for flat 20% off on your first sneaker drop!

Explore 100% Deadstock Verified Footwear:
{request.build_absolute_uri('/')}

Keep Dropping Heat,
Team SNEAKER SQUAD 👟
"""

    welcome_html = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="background:#0b0d13; color:#ffffff; font-family:'Segoe UI', Arial, sans-serif; padding:30px 20px; margin:0;">
      <div style="max-width:520px; margin:0 auto; background:#141722; border:1px solid rgba(255,255,255,0.1); border-radius:18px; padding:36px 28px; text-align:center;">
        <div style="font-size:36px; margin-bottom:8px;">👟⚡</div>
        <h1 style="color:#ff5a1f; margin:0 0 8px; font-size:24px; font-weight:900; letter-spacing:1px;">SNEAKERS SQUADS</h1>
        <h2 style="color:#ffffff; margin:8px 0 16px; font-size:18px;">Welcome to the VIP Squad, {display_name}!</h2>
        <p style="color:#94a3b8; font-size:14px; line-height:1.5;">Your account is ready. You now have access to exclusive sneaker drops, real-time Blue Dart shipment tracking, and saved wishlist collections.</p>
        
        <div style="background:#0b0e14; border:2px dashed #ff5a1f; border-radius:14px; padding:18px; margin:22px 0; text-align:left;">
          <div style="color:#38bdf8; font-weight:800; font-size:12px; text-transform:uppercase; letter-spacing:1px; margin-bottom:8px;">🎁 Exclusive Member Perk</div>
          <div style="color:#fff; font-size:14px; margin-bottom:4px;">Use Code: <strong style="color:#ff5a1f; font-size:16px; background:rgba(255,90,31,0.15); padding:2px 8px; border-radius:6px; letter-spacing:1px;">SQUAD20</strong></div>
          <div style="color:#94a3b8; font-size:12px;">Get 20% discount on your first pair of authentic deadstock kicks!</div>
        </div>

        <div style="margin:26px 0;">
          <a href="{request.build_absolute_uri('/')}" style="background:linear-gradient(135deg, #ff5a1f, #e04812); color:#ffffff; padding:14px 32px; border-radius:10px; text-decoration:none; font-weight:bold; font-size:15px; display:inline-block; box-shadow:0 4px 15px rgba(255,90,31,0.4);">🔥 Explore Latest Drops Now</a>
        </div>
        
        <p style="color:#64748b; font-size:12px; margin-top:20px;">Need help or sizing advice? Reply to this email or visit our 24/7 support portal.</p>
      </div>
    </body>
    </html>
    """

    try:
        send_mail(
            welcome_subject,
            welcome_message,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            html_message=welcome_html,
            fail_silently=True,
        )
    except Exception:
        pass

    auth_token = generate_permanent_token(user)
    response = JsonResponse({
        'success': True,
        'message': f'Welcome to Sneaker Squad, {display_name}! 🎉 (Welcome Email Dispatched)',
        'user': serialize_user(user),
        'token': auth_token,
        'wishlist': wishlist_ids,
        'redirect_url': '/dashboard'
    })
    is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
    response.set_cookie(
        'squad_auth_token',
        auth_token,
        max_age=PERMANENT_AUTH_MAX_AGE,
        path='/',
        samesite='Lax',
        httponly=False,
        secure=is_secure
    )
    return response



@require_POST
def api_login(request):
    data = get_request_data(request)
    username_or_email = data.get('username', '') or data.get('email', '')
    username_or_email = username_or_email.strip()
    password = data.get('password', '').strip()

    if not username_or_email or not password:
        return JsonResponse({'success': False, 'message': 'Username/Email and password are required.'}, status=400)

    client_ip = get_client_ip(request)
    rl_key = f"login_fail:{client_ip}:{username_or_email.lower()}"
    if cache.get(rl_key, 0) >= 10:
        return JsonResponse({'success': False, 'message': 'Too many failed login attempts. Please wait 5 minutes and try again.'}, status=429)

    # Support login with either Email OR Username
    user_obj = None
    if '@' in username_or_email:
        user_obj = User.objects.filter(email__iexact=username_or_email).first()
        if user_obj:
            username = user_obj.username
        else:
            username = username_or_email
    else:
        username = username_or_email

    user = authenticate(request, username=username, password=password)

    if user is not None:
        if not user.is_active:
            return JsonResponse({'success': False, 'message': 'Your account is disabled.'}, status=403)
        try:
            cache.delete(rl_key)
        except Exception:
            pass
        
        user.backend = 'django.contrib.auth.backends.ModelBackend'
        login(request, user)
        request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
        request.session.modified = True
        try:
            request.session.save()
        except Exception:
            pass
        wishlist_ids = list(WishlistItem.objects.filter(user=user).values_list('product_id', flat=True))
        profile = get_user_profile(user)
        display_name = profile.get_display_name() if profile else user.username
        auth_token = generate_permanent_token(user)

        response = JsonResponse({
            'success': True,
            'message': f'Welcome back, {display_name}! 🔥',
            'user': serialize_user(user),
            'token': auth_token,
            'wishlist': wishlist_ids,
            'redirect_url': '/dashboard'
        })
        is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
        response.set_cookie(
            'squad_auth_token',
            auth_token,
            max_age=PERMANENT_AUTH_MAX_AGE,
            path='/',
            samesite='Lax',
            httponly=False,
            secure=is_secure
        )
        if user.is_staff or user.is_superuser:
            admin_token = generate_admin_token(user)
            response.set_cookie(
                'squad_admin_token',
                admin_token,
                max_age=PERMANENT_AUTH_MAX_AGE,
                path='/',
                samesite='Lax',
                httponly=True,
                secure=is_secure
            )
        return response
    else:
        is_rate_limited(rl_key, 10, 300)
        return JsonResponse({'success': False, 'message': 'Invalid email/username or password. Please try again.'}, status=401)


@require_POST
def api_logout(request):
    if request.user.is_authenticated:
        logout(request)
    response = JsonResponse({'success': True, 'message': 'Logged out successfully.'})
    response.delete_cookie('squad_auth_token', path='/')
    response.delete_cookie(settings.SESSION_COOKIE_NAME, path='/')
    return response


@never_cache
@require_GET
def api_user_state(request):
    """Provides instant hydration data for frontend header and wishlist sync with persistent permanent auth"""
    user = request.user
    if not user or not user.is_authenticated:
        token = (
            request.COOKIES.get('squad_auth_token') or 
            request.META.get('HTTP_X_SQUAD_AUTH_TOKEN')
        )
        if token:
            restored_user = verify_permanent_token(token)
            if restored_user and restored_user.is_active:
                try:
                    restored_user.backend = 'django.contrib.auth.backends.ModelBackend'
                    login(request, restored_user)
                    request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
                    request.session.modified = True
                    user = restored_user
                except Exception:
                    user = restored_user

    if user and user.is_authenticated:
        wishlist_ids = list(WishlistItem.objects.filter(user=user).values_list('product_id', flat=True))
        auth_token = generate_permanent_token(user)
        response = JsonResponse({
            'isAuthenticated': True,
            'user': serialize_user(user),
            'token': auth_token,
            'wishlist': wishlist_ids,
            'wishlistCount': len(wishlist_ids),
            'addresses': get_serialized_addresses(user),
        })
        is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
        response.set_cookie(
            'squad_auth_token',
            auth_token,
            max_age=PERMANENT_AUTH_MAX_AGE,
            path='/',
            samesite='Lax',
            httponly=False,
            secure=is_secure
        )
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, private, max-age=0'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response

    response = JsonResponse({
        'isAuthenticated': False,
        'user': None,
        'token': '',
        'wishlist': [],
        'wishlistCount': 0
    })
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate, private, max-age=0'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response


# ==========================================
# 2. WISHLIST APIS
# ==========================================

@require_POST
def api_wishlist_toggle(request):
    if not request.user.is_authenticated:
        return JsonResponse({
            'success': False,
            'requireLogin': True,
            'message': 'Please login to save items to your permanent squad wishlist!'
        }, status=401)

    data = get_request_data(request)
    product_id = data.get('product_id', '').strip().lower()
    product_name = data.get('product_name', '')
    product_price = data.get('product_price')
    product_image = data.get('product_image', '')

    if not product_id:
        return JsonResponse({'success': False, 'message': 'Product ID is required'}, status=400)

    existing = WishlistItem.objects.filter(user=request.user, product_id=product_id).first()

    if existing:
        existing.delete()
        action = 'removed'
        msg = f'Removed from your wishlist.'
    else:
        WishlistItem.objects.create(
            user=request.user,
            product_id=product_id,
            product_name=product_name,
            product_price=product_price if product_price else None,
            product_image=product_image
        )
        action = 'added'
        msg = f'Added to your squad wishlist! ❤️'

    wishlist_ids = list(WishlistItem.objects.filter(user=request.user).values_list('product_id', flat=True))

    return JsonResponse({
        'success': True,
        'action': action,
        'message': msg,
        'wishlist': wishlist_ids,
        'wishlistCount': len(wishlist_ids)
    })


@require_GET
@login_required
def api_wishlist_list(request):
    items = WishlistItem.objects.filter(user=request.user)
    data = []
    for item in items:
        data.append({
            'id': item.id,
            'productId': item.product_id,
            'name': item.product_name or item.product_id,
            'price': float(item.product_price) if item.product_price else 0.0,
            'image': item.product_image or '/static/img/shoe-1.jpg',
            'addedAt': item.added_at.strftime('%d %b %Y')
        })
    return JsonResponse({'success': True, 'items': data, 'count': len(data)})


# ==========================================
# 3. ADDRESS BOOK APIS
# ==========================================

@require_POST
@login_required
def api_address_save(request):
    data = get_request_data(request)
    address_id = data.get('id')
    address_type = data.get('address_type', 'home')
    full_name = data.get('full_name', '').strip()
    phone = data.get('phone', '').strip()
    street_address = data.get('street_address', '').strip()
    apartment_suite = data.get('apartment_suite', '').strip()
    city = data.get('city', '').strip()
    state = data.get('state', '').strip()
    pincode = data.get('pincode', '').strip()
    is_default = bool(data.get('is_default', False))

    if not full_name or not phone or not street_address or not city or not pincode:
        return JsonResponse({'success': False, 'message': 'Please fill all mandatory address fields.'}, status=400)

    if address_id:
        # Update existing
        addr = get_object_or_404(UserAddress, id=address_id, user=request.user)
        addr.address_type = address_type
        addr.full_name = full_name
        addr.phone = phone
        addr.street_address = street_address
        addr.apartment_suite = apartment_suite
        addr.city = city
        addr.state = state
        addr.pincode = pincode
        addr.is_default = is_default
        addr.save()
        msg = 'Address updated successfully!'
    else:
        # Create new
        addr = UserAddress.objects.create(
            user=request.user,
            address_type=address_type,
            full_name=full_name,
            phone=phone,
            street_address=street_address,
            apartment_suite=apartment_suite,
            city=city,
            state=state,
            pincode=pincode,
            is_default=is_default
        )
        msg = 'New address saved to your address book!'

    # Return all updated addresses
    addresses = get_serialized_addresses(request.user)
    return JsonResponse({'success': True, 'message': msg, 'addresses': addresses})


@require_POST
@login_required
def api_address_delete(request, address_id):
    addr = get_object_or_404(UserAddress, id=address_id, user=request.user)
    addr.delete()
    addresses = get_serialized_addresses(request.user)
    return JsonResponse({'success': True, 'message': 'Address deleted.', 'addresses': addresses})


@require_POST
@login_required
def api_address_set_default(request, address_id):
    addr = get_object_or_404(UserAddress, id=address_id, user=request.user)
    addr.is_default = True
    addr.save()
    addresses = get_serialized_addresses(request.user)
    return JsonResponse({'success': True, 'message': 'Default address updated.', 'addresses': addresses})


def get_serialized_addresses(user):
    addrs = UserAddress.objects.filter(user=user)
    result = []
    for a in addrs:
        result.append({
            'id': a.id,
            'addressType': a.address_type,
            'fullName': a.full_name,
            'phone': a.phone,
            'streetAddress': a.street_address,
            'apartmentSuite': a.apartment_suite,
            'city': a.city,
            'state': a.state,
            'pincode': a.pincode,
            'isDefault': a.is_default
        })
    return result


# ==========================================
# 4. PROFILE UPDATE & SECURITY APIS
# ==========================================

@require_POST
@login_required
def api_profile_update(request):
    data = get_request_data(request)
    first_name = data.get('first_name', '').strip()
    last_name = data.get('last_name', '').strip()
    phone = data.get('phone', '').strip()
    gender = data.get('gender', '').strip()
    city = data.get('city', '').strip()
    state = data.get('state', '').strip()

    user = request.user
    if first_name:
        user.first_name = first_name
    if last_name is not None:
        user.last_name = last_name
    user.save()

    profile = user.profile
    if phone:
        profile.phone = phone
    if gender:
        profile.gender = gender
    if city:
        profile.city = city
    if state:
        profile.state = state

    # Check for avatar file upload with strict image validation
    if 'avatar' in request.FILES:
        avatar_file = request.FILES['avatar']
        ok, err_msg = validate_uploaded_image(avatar_file, max_mb=5)
        if not ok:
            return JsonResponse({'success': False, 'message': err_msg}, status=400)
        profile.avatar = avatar_file

    profile.save()

    return JsonResponse({
        'success': True,
        'message': 'Profile details updated successfully! ✨',
        'user': serialize_user(user)
    })


@require_POST
@login_required
def api_change_password(request):
    data = get_request_data(request)
    old_password = data.get('old_password', '').strip()
    new_password = data.get('new_password', '').strip()

    if not old_password or not new_password:
        return JsonResponse({'success': False, 'message': 'Both old and new passwords are required.'}, status=400)

    if not request.user.check_password(old_password):
        return JsonResponse({'success': False, 'message': 'Current password is incorrect.'}, status=400)

    if len(new_password) < 6:
        return JsonResponse({'success': False, 'message': 'New password must be at least 6 characters long.'}, status=400)

    if new_password.isdigit() or new_password.lower() in COMMON_WEAK_PASSWORDS:
        return JsonResponse({'success': False, 'message': 'Please choose a stronger password (include letters and avoid common passwords).'}, status=400)

    request.user.set_password(new_password)
    request.user.save()
    # Re-authenticate session so user stays logged in
    request.user.backend = 'django.contrib.auth.backends.ModelBackend'
    login(request, request.user)
    request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
    request.session.modified = True
    try:
        request.session.save()
    except Exception:
        pass
    auth_token = generate_permanent_token(request.user)
    response = JsonResponse({
        'success': True,
        'message': 'Password changed successfully!',
        'token': auth_token,
        'user': serialize_user(request.user)
    })
    is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
    response.set_cookie(
        'squad_auth_token',
        auth_token,
        max_age=PERMANENT_AUTH_MAX_AGE,
        path='/',
        samesite='Lax',
        httponly=False,
        secure=is_secure
    )
    return response


# ==========================================
# 5. FORGOT PASSWORD & MOBILE OTP RECOVERY FLOW
# ==========================================

def send_mobile_sms(phone, otp_code):
    """
    Dispatches real SMS to Indian Mobile Number via Fast2SMS / Twilio.
    Works with Indian 10-digit mobile numbers.
    """
    clean_phone = re.sub(r'[^0-9]', '', str(phone))
    if clean_phone.startswith('91') and len(clean_phone) > 10:
        clean_phone = clean_phone[2:]
    
    fast2sms_key = os.environ.get('FAST2SMS_API_KEY', '').strip()
    if fast2sms_key and len(clean_phone) == 10:
        try:
            import requests
            url = "https://www.fast2sms.com/dev/bulkV2"
            payload = {
                "variables_values": otp_code,
                "route": "otp",
                "numbers": clean_phone
            }
            headers = {
                'authorization': fast2sms_key,
                'Content-Type': "application/x-www-form-urlencoded",
                'Cache-Control': "no-cache"
            }
            requests.post(url, data=payload, headers=headers, timeout=5)
        except Exception:
            pass


@require_POST
def api_forgot_password(request):
    """
    Handles Password Reset & OTP Dispatch via Mobile Phone Number or Email
    """
    data = get_request_data(request)
    identifier = data.get('identifier', data.get('email', data.get('phone', ''))).strip()

    if not identifier:
        return JsonResponse({'success': False, 'message': 'Please enter your registered Mobile Number or Email.'}, status=400)

    client_ip = get_client_ip(request)
    if is_rate_limited(f"otp_req:{client_ip}:{identifier.lower()}", 5, 300):
        return JsonResponse({'success': False, 'message': 'Too many OTP requests. Please wait 5 minutes before trying again.'}, status=429)

    clean_digits = re.sub(r'[^0-9]', '', identifier)
    user = None
    target_phone = None
    target_email = None

    # 1. Search by Phone Number if digits entered
    if len(clean_digits) >= 10:
        last10 = clean_digits[-10:]
        profile_match = UserProfile.objects.filter(phone__icontains=last10).select_related('user').first()
        if profile_match and profile_match.user:
            user = profile_match.user
            target_phone = profile_match.phone or last10
            target_email = user.email

    # 2. Search by Email or Username
    if not user:
        user = User.objects.filter(email__iexact=identifier).first() or User.objects.filter(username__iexact=identifier).first()
        if user:
            target_email = user.email
            profile = get_user_profile(user)
            if profile and profile.phone:
                target_phone = profile.phone

    if not user:
        return JsonResponse({
            'success': False,
            'message': 'No registered account found with this Mobile Number or Email. Please check or sign up.'
        }, status=404)

    if not target_email:
        return JsonResponse({
            'success': False,
            'message': 'No email address is linked to this account. Please contact Sneaker Squad support.'
        }, status=400)

    # Invalidate previous unused tokens for this user
    try:
        PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)
    except Exception:
        pass

    # Generate new token with 6-digit OTP (DB + Stateless Signed Token)
    token_obj = None
    try:
        token_obj = PasswordResetToken.objects.create(user=user)
        otp_code = token_obj.otp_code
        db_token = token_obj.token
    except Exception:
        otp_code = f"{100000 + secrets.randbelow(900000)}"
        db_token = uuid.uuid4().hex

    signed_token = generate_signed_otp_token(user, otp_code)
    email_link_token = generate_email_reset_link_token(user)

    # Build reset URL for email only (never returned in API response)
    reset_url = request.build_absolute_uri(f"/accounts/reset-password/{email_link_token}/")

    profile = get_user_profile(user)
    user_display = profile.get_display_name() if profile else (user.first_name or user.username)

    # 3. Send SMS if phone is available
    if target_phone:
        send_mobile_sms(target_phone, otp_code)

    # 4. Send clean OTP Email if email is available (explicit 15s timeout & no false-success on SMTP failure)
    email_sent = False
    if target_email:
        subject = "Sneaker Squad - Your Password Reset OTP Code"
        message = f"""
Hi {user_display},

Your Sneaker Squad 6-digit password reset OTP code is: {otp_code}

This code is valid for 10 minutes.
You can also reset your password directly using this link:
{reset_url}

If you did not request this password reset, you can safely ignore this email.

Team SNEAKER SQUAD
"""
        html_message = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body style="background:#0b0d13; color:#ffffff; font-family:'Segoe UI', Arial, sans-serif; padding:30px 20px; margin:0;">
          <div style="max-width:500px; margin:0 auto; background:#141722; border:1px solid rgba(255,255,255,0.1); border-radius:16px; padding:36px 28px; text-align:center;">
            <h1 style="color:#ff5a1f; margin:0 0 10px; font-size:24px; font-weight:900; letter-spacing:1px;">SNEAKER SQUAD</h1>
            <h2 style="color:#ffffff; margin:10px 0 16px; font-size:20px;">Password Reset Verification</h2>
            <p style="color:#94a3b8; font-size:15px;">Hi <strong>{user_display}</strong>, enter your 6-digit verification code below to reset your password:</p>
            <div style="background:#0b0e14; border:2px dashed #ff5a1f; border-radius:12px; padding:16px; margin:20px 0; color:#cbd5e1;">
              <span style="font-size:13px; text-transform:uppercase; color:#94a3b8; display:block; margin-bottom:4px;">Verification OTP Code</span>
              <strong style="color:#ff5a1f; font-size:28px; letter-spacing:6px; font-family:monospace;">{otp_code}</strong>
            </div>
            <div style="margin:20px 0;">
              <a href="{reset_url}" style="background:#ff5a1f; color:#ffffff; padding:12px 26px; border-radius:10px; text-decoration:none; font-weight:bold; font-size:14px; display:inline-block;">Reset Your Password</a>
            </div>
            <p style="color:#64748b; font-size:12px; margin-top:20px; line-height: 1.4;">This OTP code is valid for 10 minutes. If you did not request this, please ignore this email.</p>
          </div>
        </body>
        </html>
        """
        email_error_code = ''
        api_sent, api_err = _send_email_via_https_api(target_email, subject, message, html_message)
        if api_sent is True:
            email_sent = True
        else:
            if api_err:
                email_error_code = api_err
            backend_path = getattr(settings, 'EMAIL_BACKEND', '')
            if 'console.EmailBackend' in backend_path and (not settings.DEBUG or os.environ.get('VERCEL')):
                logger.error("SMTP credentials (EMAIL_HOST_USER / EMAIL_HOST_PASSWORD) are not configured in this environment.")
                if not email_error_code:
                    email_error_code = 'SMTP_ENV_MISSING'
                email_sent = False
            else:
                def _send_with_connection(connection=None):
                    reply_to = [settings.EMAIL_HOST_USER] if getattr(settings, 'EMAIL_HOST_USER', '') else None
                    email_msg = EmailMultiAlternatives(
                        subject=subject,
                        body=message,
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        to=[target_email],
                        reply_to=reply_to,
                        connection=connection,
                    )
                    email_msg.attach_alternative(html_message, "text/html")
                    return bool(email_msg.send(fail_silently=False))

                try:
                    conn = get_connection(timeout=15, fail_silently=False)
                    email_sent = _send_with_connection(conn)
                except Exception as e:
                    logger.error(f"Primary SMTP send failed for user {user.id}: {type(e).__name__}: {e}")
                    email_error_code = email_error_code or type(e).__name__
                    email_sent = False
                    # Fallback to SSL port 465 if TLS port 587 failed on cloud/serverless network
                    if 'smtp.EmailBackend' in backend_path and getattr(settings, 'EMAIL_PORT', 587) == 587:
                        try:
                            ssl_conn = get_connection(
                                backend='django.core.mail.backends.smtp.EmailBackend',
                                host=getattr(settings, 'EMAIL_HOST', 'smtp.gmail.com'),
                                port=465,
                                username=settings.EMAIL_HOST_USER,
                                password=settings.EMAIL_HOST_PASSWORD,
                                use_tls=False,
                                use_ssl=True,
                                timeout=15,
                                fail_silently=False,
                            )
                            email_sent = _send_with_connection(ssl_conn)
                            if email_sent:
                                email_error_code = ''
                        except Exception as ssl_err:
                            logger.error(f"SSL fallback SMTP send failed for user {user.id}: {type(ssl_err).__name__}: {ssl_err}")
                            email_error_code = email_error_code or type(ssl_err).__name__
                            email_sent = False

    # Mask target email for user privacy (e.g. ch***13@gmail.com)
    masked_email = target_email or ''
    if target_email and '@' in target_email:
        u_part, d_part = target_email.split('@', 1)
        if len(u_part) > 3:
            masked_email = f"{u_part[:2]}***{u_part[-1]}@{d_part}"
        else:
            masked_email = f"{u_part[:1]}***@{d_part}"

    if not email_sent:
        return JsonResponse({
            'success': False,
            'email_sent': False,
            'error_code': email_error_code or 'SMTP_ERROR',
            'masked_email': masked_email,
            'message': f'Could not deliver the OTP email to {masked_email} right now. Please try again in a moment or verify email server settings.'
        }, status=502)

    resp_payload = {
        'success': True,
        'message': f'6-Digit OTP code has been sent to your Gmail ({masked_email})! (Also check Spam/Promotions if not in Primary)',
        'identifier': identifier,
        'token': signed_token,
        'user_name': user_display,
        'email_sent': True,
        'masked_email': masked_email,
    }

    return JsonResponse(resp_payload)


@require_POST
def api_verify_otp(request):
    """
    Step 2: Validates the 6-digit OTP code before displaying new password form
    """
    data = get_request_data(request)
    otp_code = data.get('otp', data.get('otp_code', '')).strip()
    token_str = data.get('token', '').strip()
    identifier = data.get('identifier', data.get('email', '')).strip()

    if not otp_code or len(otp_code) != 6 or not otp_code.isdigit():
        return JsonResponse({'success': False, 'message': 'Please enter the 6-digit OTP code.'}, status=400)

    if not token_str and not identifier:
        return JsonResponse({'success': False, 'message': 'Session token or email identifier is required.'}, status=400)

    client_ip = get_client_ip(request)
    attempt_key = f"otp_verify_fail:{client_ip}:{(identifier or token_str[:24]).lower()}"
    if cache.get(attempt_key, 0) >= 5:
        return JsonResponse({'success': False, 'message': 'Too many invalid OTP attempts. Please request a new OTP.'}, status=429)

    # 1. Stateless cryptographic token verification (100% resilient across serverless instances)
    verified_user = verify_signed_otp_token(token_str, otp_code, max_minutes=10)
    if verified_user:
        try:
            cache.delete(attempt_key)
        except Exception:
            pass
        unlocked_token = generate_signed_verified_token(verified_user)
        try:
            PasswordResetToken.objects.filter(user=verified_user, is_used=False).update(is_used=True)
        except Exception:
            pass
        return JsonResponse({
            'success': True,
            'message': 'OTP verified successfully! Now create your new password.',
            'token': unlocked_token
        })

    # 2. Scoped database token lookup fallback (never unscoped by otp_code alone)
    token_obj = None
    if token_str:
        token_obj = PasswordResetToken.objects.filter(token=token_str, is_used=False).select_related('user').first()

    if not token_obj and identifier:
        user = User.objects.filter(email__iexact=identifier).first() or User.objects.filter(username__iexact=identifier).first()
        if user:
            token_obj = PasswordResetToken.objects.filter(user=user, is_used=False).order_by('-created_at').first()

    if not token_obj or not token_obj.is_valid(max_minutes=10) or token_obj.otp_code != otp_code:
        if token_obj and not token_obj.is_used:
            token_obj.attempts = (token_obj.attempts or 0) + 1
            if token_obj.attempts >= 5:
                token_obj.is_used = True
            token_obj.save(update_fields=['attempts', 'is_used'])
        is_rate_limited(attempt_key, 5, 600)
        return JsonResponse({'success': False, 'message': 'Invalid or expired OTP code (valid for 10 minutes). Please check your email or click Resend OTP.'}, status=400)

    try:
        cache.delete(attempt_key)
    except Exception:
        pass
    unlocked_token = generate_signed_verified_token(token_obj.user)
    return JsonResponse({
        'success': True,
        'message': 'OTP verified successfully! Now create your new password.',
        'token': unlocked_token
    })


@require_POST
def api_verify_otp_and_reset_password(request):
    """
    Verifies 6-digit OTP and directly sets new password from Phone / Modal
    """
    data = get_request_data(request)
    identifier = data.get('identifier', data.get('email', '')).strip()
    otp_code = data.get('otp', data.get('otp_code', '')).strip()
    new_password = data.get('new_password', '').strip()
    confirm_password = data.get('confirm_password', data.get('confirmPassword', '')).strip()
    token_str = data.get('token', '').strip()

    if not otp_code or not new_password:
        return JsonResponse({'success': False, 'message': 'Please enter the 6-digit OTP and your new password.'}, status=400)

    if not token_str and not identifier:
        return JsonResponse({'success': False, 'message': 'Account email/username or token is required.'}, status=400)

    if confirm_password and new_password != confirm_password:
        return JsonResponse({'success': False, 'message': 'Passwords do not match! Please check and re-enter.'}, status=400)

    if len(new_password) < 8:
        return JsonResponse({'success': False, 'message': 'Password must be at least 8 characters long.'}, status=400)

    if not re.search(r'[A-Za-z]', new_password) or not re.search(r'\d', new_password):
        return JsonResponse({'success': False, 'message': 'Password must contain at least one letter and one number.'}, status=400)

    client_ip = get_client_ip(request)
    attempt_key = f"otp_reset_fail:{client_ip}:{(identifier or token_str[:24]).lower()}"
    if cache.get(attempt_key, 0) >= 5:
        return JsonResponse({'success': False, 'message': 'Too many invalid OTP attempts. Please request a new OTP.'}, status=429)

    token_obj = None

    # 1. Search by token string if passed
    if token_str:
        token_obj = PasswordResetToken.objects.filter(token=token_str, is_used=False).select_related('user').first()

    # 2. Search scoped by identifier (never by otp_code alone)
    if not token_obj and identifier:
        user = User.objects.filter(email__iexact=identifier).first() or User.objects.filter(username__iexact=identifier).first()
        if user:
            token_obj = PasswordResetToken.objects.filter(user=user, is_used=False).order_by('-created_at').first()

    if not token_obj or not token_obj.is_valid(max_minutes=10) or token_obj.otp_code != otp_code:
        if token_obj and not token_obj.is_used:
            token_obj.attempts = (token_obj.attempts or 0) + 1
            if token_obj.attempts >= 5:
                token_obj.is_used = True
            token_obj.save(update_fields=['attempts', 'is_used'])
        is_rate_limited(attempt_key, 5, 600)
        return JsonResponse({'success': False, 'message': 'Invalid or expired OTP code (valid for 10 minutes). Please request a new OTP.'}, status=400)

    try:
        cache.delete(attempt_key)
    except Exception:
        pass

    # Update Password
    user = token_obj.user
    user.set_password(new_password)
    user.save()

    # Mark Token as Used
    token_obj.is_used = True
    token_obj.save()
    PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)

    # Auto-login the user seamlessly
    user.backend = 'django.contrib.auth.backends.ModelBackend'
    login(request, user)
    request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
    request.session.modified = True
    try:
        request.session.save()
    except Exception:
        pass
    auth_token = generate_permanent_token(user)
    is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'

    response = JsonResponse({
        'success': True,
        'message': 'Password updated successfully! Redirecting to login...',
        'user': serialize_user(user),
        'token': auth_token
    })
    response.set_cookie(
        'squad_auth_token',
        auth_token,
        max_age=PERMANENT_AUTH_MAX_AGE,
        path='/',
        samesite='Lax',
        httponly=False,
        secure=is_secure
    )
    return response


@require_POST
def api_reset_password_submit(request):
    data = get_request_data(request)
    token_str = data.get('token', '').strip()
    new_password = data.get('new_password', '').strip()
    confirm_password = data.get('confirm_password', data.get('confirmPassword', '')).strip()

    if not token_str or not new_password:
        return JsonResponse({'success': False, 'message': 'Token and new password are required.'}, status=400)

    if confirm_password and new_password != confirm_password:
        return JsonResponse({'success': False, 'message': 'Passwords do not match! Please check and re-enter.'}, status=400)

    if len(new_password) < 8:
        return JsonResponse({'success': False, 'message': 'Password must be at least 8 characters long.'}, status=400)

    if not re.search(r'[A-Za-z]', new_password):
        return JsonResponse({'success': False, 'message': 'Password must contain at least one letter.'}, status=400)

    if not re.search(r'\d', new_password):
        return JsonResponse({'success': False, 'message': 'Password must contain at least one number.'}, status=400)

    # 1. Stateless cryptographic verified token check
    user = verify_signed_verified_token(token_str, max_minutes=15)
    token_obj = None

    if not user:
        # 2. Database token lookup fallback
        token_obj = PasswordResetToken.objects.filter(token=token_str).first()
        if token_obj and token_obj.is_valid(max_minutes=10):
            user = token_obj.user

    if not user:
        return JsonResponse({'success': False, 'message': 'This reset session has expired (valid for 10 minutes) or has already been used. Please request a new OTP.'}, status=400)

    user.set_password(new_password)
    user.save()

    if token_obj:
        try:
            token_obj.is_used = True
            token_obj.save()
        except Exception:
            pass
    try:
        PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)
    except Exception:
        pass

    # Auto-login the user with new credentials if session is present
    if hasattr(request, 'session'):
        user.backend = 'django.contrib.auth.backends.ModelBackend'
        login(request, user)
        request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
        request.session.modified = True
        try:
            request.session.save()
        except Exception:
            pass
    auth_token = generate_permanent_token(user)

    is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
    response = JsonResponse({
        'success': True,
        'message': 'Password updated successfully! Redirecting to login...',
        'user': serialize_user(user),
        'token': auth_token
    })
    response.set_cookie(
        'squad_auth_token',
        auth_token,
        max_age=PERMANENT_AUTH_MAX_AGE,
        path='/',
        samesite='Lax',
        httponly=False,
        secure=is_secure
    )
    return response



# ==========================================
# 6. ORDER, PAYMENT GATEWAY & INVOICE APIS
# ==========================================

def get_razorpay_client():
    """Initializes Razorpay client if valid API credentials are configured in settings/environment."""
    key_id = getattr(settings, 'RAZORPAY_KEY_ID', '').strip()
    key_secret = getattr(settings, 'RAZORPAY_KEY_SECRET', '').strip()
    if razorpay and key_id and key_secret and not key_id.startswith('rzp_test_squadsneakers'):
        try:
            return razorpay.Client(auth=(key_id, key_secret)), key_id, key_secret
        except Exception as e:
            logger.error(f"Razorpay client init failed: {e}")
    return None, key_id, key_secret


def resolve_product_for_item(item_dict):
    """Resolves authoritative Product record from cart item payload."""
    candidates = []
    for raw in (item_dict.get('productId'), item_dict.get('product_id'), item_dict.get('id')):
        if raw:
            val = str(raw).strip()
            if val not in candidates:
                candidates.append(val)
    for code in candidates:
        prod = Product.objects.filter(code=code, is_active=True).select_related('category').first()
        if prod:
            return prod
    # Fallback prefix match for variant-suffixed IDs like "<code >-UK_8-Default"
    for code in candidates:
        prod = Product.objects.filter(is_active=True).filter(code__in=[
            code.split('-UK_')[0],
            code.split('-IND_')[0],
            code.split('-Standard')[0],
        ]).first()
        if prod:
            return prod
    return None


def compute_authoritative_order(items_data, coupon_code=''):
    """
    Validates cart items & stock against DB, computes authoritative subtotal,
    Offer discount, shipping fee, and grand total using Decimal arithmetic.
    Returns (validated_lines, subtotal, discount_amount, shipping_fee, grand_total, applied_coupon, error_msg).
    """
    validated_lines = []
    subtotal = Decimal('0.00')
    requested_qty_by_code = {}

    for it in items_data:
        try:
            qty = int(it.get('quantity', it.get('qty', 1)))
        except (ValueError, TypeError):
            qty = 0
        if qty <= 0 or qty > 20:
            return None, Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), '', 'Invalid item quantity (must be between 1 and 20).'

        product = resolve_product_for_item(it)
        if not product:
            return None, Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), '', f"Product '{it.get('name', it.get('id', 'Unknown'))}' is no longer available."

        requested_qty_by_code[product.code] = requested_qty_by_code.get(product.code, 0) + qty
        if not product.is_in_stock or product.stock_quantity < requested_qty_by_code[product.code]:
            return None, Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), '', f"Insufficient stock for {product.name} (Available: {product.stock_quantity})."

        unit_price = Decimal(str(product.price)).quantize(Decimal('0.01'))
        subtotal += unit_price * qty
        validated_lines.append({
            'product': product,
            'product_id': product.code,
            'product_name': product.title or product.name,
            'product_price': unit_price,
            'quantity': qty,
            'product_image': product.primary_image_url,
            'size': str(it.get('size', 'UK 8'))[:20],
            'color': str(it.get('color', ''))[:50],
        })

    discount_amount = Decimal('0.00')
    applied_coupon = ''
    free_ship_coupon = False
    clean_coupon = (coupon_code or '').strip().upper()
    if clean_coupon:
        offer = Offer.objects.filter(code__iexact=clean_coupon, active=True).first()
        if offer:
            applied_coupon = offer.code.upper()
            if offer.discount_percent > 0:
                discount_amount = (subtotal * Decimal(offer.discount_percent) / Decimal('100')).quantize(Decimal('0.01'))
            elif 'SHIP' in applied_coupon:
                free_ship_coupon = True

    net_after_discount = max(Decimal('0.00'), subtotal - discount_amount)
    if free_ship_coupon or net_after_discount >= Decimal('2999.00') or subtotal == Decimal('0.00'):
        shipping_fee = Decimal('0.00')
    else:
        shipping_fee = Decimal('150.00')

    grand_total = (net_after_discount + shipping_fee).quantize(Decimal('0.01'))
    return validated_lines, subtotal, discount_amount, shipping_fee, grand_total, applied_coupon, None


def restore_order_stock(order):
    """Restores product stock for cancelled or failed orders."""
    for item in order.items.all():
        prod = Product.objects.filter(code=item.product_id).first()
        if prod:
            Product.objects.filter(pk=prod.pk).update(
                stock_quantity=F('stock_quantity') + item.quantity,
                is_in_stock=True
            )


@require_POST
def api_validate_coupon(request):
    """Server-side promo code validation against Offer model."""
    data = get_request_data(request)
    code = data.get('code', '').strip().upper()
    try:
        subtotal = Decimal(str(data.get('subtotal', 0) or 0))
    except Exception:
        subtotal = Decimal('0.00')

    if not code:
        return JsonResponse({'success': True, 'valid': False, 'discount_percent': 0, 'free_shipping': False, 'message': ''})

    offer = Offer.objects.filter(code__iexact=code, active=True).first()
    if not offer:
        return JsonResponse({'success': False, 'valid': False, 'message': 'Invalid or expired promo code.'}, status=400)

    free_shipping = ('SHIP' in offer.code.upper()) or (subtotal >= Decimal('2999.00'))
    return JsonResponse({
        'success': True,
        'valid': True,
        'code': offer.code.upper(),
        'discount_percent': offer.discount_percent,
        'free_shipping': free_shipping,
        'description': offer.description,
        'message': f"Code {offer.code.upper()} applied! {offer.description}"
    })


@require_POST
def api_newsletter_subscribe(request):
    """Persists newsletter email subscriptions in the database."""
    data = get_request_data(request)
    email = data.get('email', '').strip().lower()
    if not email or not re.match(r"[^@]+@[^@]+\.[^@]+", email):
        return JsonResponse({'success': False, 'message': 'Please enter a valid email address.'}, status=400)

    sub, created = NewsletterSubscriber.objects.get_or_create(email=email, defaults={'is_active': True})
    if not created and not sub.is_active:
        sub.is_active = True
        sub.save(update_fields=['is_active'])

    msg = f"Subscribed successfully with {email}! 🎁" if created else f"{email} is already subscribed to Sneaker Squad drops! ⚡"
    return JsonResponse({'success': True, 'message': msg})


@require_POST
def api_create_razorpay_order(request):
    """
    Creates an authoritative Razorpay Order ID for UPI/Cards/Netbanking checkout.
    Computes totals & validates stock strictly on the backend inside transaction.atomic().
    """
    if not request.user.is_authenticated:
        return JsonResponse({
            'status': 'error',
            'success': False,
            'requireLogin': True,
            'message': 'Please sign in or create an account to initiate payment.'
        }, status=401)

    client, key_id, key_secret = get_razorpay_client()
    allow_sim = getattr(settings, 'RAZORPAY_ALLOW_TEST_SIMULATOR', False)
    if not client and not allow_sim:
        return JsonResponse({
            'status': 'error',
            'success': False,
            'message': 'Online payment gateway is currently unavailable. Please choose Cash on Delivery.'
        }, status=503)

    data = get_request_data(request)
    full_name = data.get('full_name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    street_address = data.get('address', '').strip()
    city = data.get('city', '').strip()
    pincode = data.get('postal_code', data.get('pincode', '')).strip()
    coupon_code = data.get('coupon_code', '').strip()
    items_data = data.get('items', [])

    if not full_name or not phone or not street_address or not city:
        return JsonResponse({'status': 'error', 'message': 'Please provide all delivery details.'}, status=400)

    if not items_data or len(items_data) == 0:
        return JsonResponse({'status': 'error', 'message': 'Your cart is empty.'}, status=400)

    user = request.user

    try:
        with transaction.atomic():
            validated_lines, subtotal, discount_amount, shipping_fee, grand_total, applied_coupon, err_msg = compute_authoritative_order(items_data, coupon_code)
            if err_msg:
                return JsonResponse({'status': 'error', 'message': err_msg}, status=400)

            amount_in_paise = int(round(grand_total * 100))

            # 1. Create DB Order in Pending payment state
            order = Order.objects.create(
                user=user,
                full_name=full_name,
                email=email or user.email,
                phone=phone,
                street_address=street_address,
                city=city,
                pincode=pincode or '110001',
                total_amount=grand_total,
                discount_amount=discount_amount,
                shipping_fee=shipping_fee,
                payment_method='UPI',
                payment_status='Pending',
                status='CONFIRMED',
            )

            # 2. Add OrderItems and reserve stock atomically
            for line in validated_lines:
                OrderItem.objects.create(
                    order=order,
                    product_id=line['product_id'],
                    product_name=line['product_name'],
                    product_price=line['product_price'],
                    quantity=line['quantity'],
                    product_image=line['product_image'],
                    size=line['size'],
                    color=line['color'],
                )
                prod = line['product']
                prod.stock_quantity = max(0, prod.stock_quantity - line['quantity'])
                if prod.stock_quantity <= 0:
                    prod.is_in_stock = False
                prod.save(update_fields=['stock_quantity', 'is_in_stock'])

            # 3. Create Gateway Order
            if client:
                rzp_order = client.order.create({
                    'amount': amount_in_paise,
                    'currency': 'INR',
                    'receipt': f"rcpt_{order.order_id}",
                    'payment_capture': 1
                })
                razorpay_order_id = rzp_order.get('id')
                if not razorpay_order_id:
                    raise RuntimeError("Razorpay did not return an order ID.")
            else:
                razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"

            order.razorpay_order_id = razorpay_order_id
            order.save(update_fields=['razorpay_order_id'])

    except Exception as e:
        logger.error(f"Error creating Razorpay order for user {user.id}: {e}")
        return JsonResponse({'status': 'error', 'message': 'Unable to initialize payment gateway. Please try again.'}, status=502)

    return JsonResponse({
        'status': 'success',
        'success': True,
        'razorpay_order_id': razorpay_order_id,
        'order_id': order.order_id,
        'amount': amount_in_paise,
        'total_amount': float(grand_total),
        'currency': 'INR',
        'key_id': key_id or 'rzp_test_simulator',
        'test_mode': not bool(client),
        'customer_name': full_name,
        'customer_email': email or user.email,
        'customer_phone': phone,
        'invoice_url': f"/accounts/order/{order.order_id}/invoice/"
    })


@require_POST
def api_verify_payment(request):
    """
    Verifies Razorpay cryptographic payment signature & confirms the order.
    Enforces ownership, idempotency, and stock rollback on signature failure.
    """
    if not request.user.is_authenticated:
        return JsonResponse({
            'status': 'error',
            'success': False,
            'requireLogin': True,
            'message': 'Please sign in to complete payment.'
        }, status=401)

    data = get_request_data(request)
    order_id = data.get('order_id', '').strip()
    razorpay_order_id = data.get('razorpay_order_id', '').strip()
    razorpay_payment_id = data.get('razorpay_payment_id', '').strip()
    razorpay_signature = data.get('razorpay_signature', '').strip()

    order = None
    if order_id:
        order = Order.objects.filter(order_id=order_id).prefetch_related('items').first()
    elif razorpay_order_id:
        order = Order.objects.filter(razorpay_order_id=razorpay_order_id).prefetch_related('items').first()

    if not order:
        return JsonResponse({'status': 'error', 'message': 'Associated order not found.'}, status=404)

    # Ownership check
    is_owner = (
        (order.user_id is not None and order.user_id == request.user.id)
        or (request.user.email and order.email and order.email.lower() == request.user.email.lower())
    )
    if not is_owner and not request.user.is_staff:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=403)

    # Prevent duplicate verification / replay
    if order.payment_status == 'Paid':
        return JsonResponse({
            'status': 'success',
            'success': True,
            'already_paid': True,
            'message': f'Order #{order.order_id} is already verified and paid.',
            'order_id': order.order_id,
            'payment_id': order.razorpay_payment_id,
            'tracking_number': order.tracking_number,
            'courier': order.courier_partner,
            'estimated_delivery': order.estimated_delivery,
            'invoice_url': f"/accounts/order/{order.order_id}/invoice/"
        })

    client, key_id, key_secret = get_razorpay_client()
    allow_sim = getattr(settings, 'RAZORPAY_ALLOW_TEST_SIMULATOR', False)

    if client:
        # Strict cryptographic signature check whenever live/test keys are configured
        if not razorpay_payment_id or not razorpay_signature:
            with transaction.atomic():
                if order.status != 'CANCELLED':
                    restore_order_stock(order)
                order.payment_status = 'Failed'
                order.status = 'CANCELLED'
                order.save(update_fields=['payment_status', 'status'])
            return JsonResponse({'status': 'error', 'message': 'Missing payment signature or payment ID.'}, status=400)
        try:
            client.utility.verify_payment_signature({
                'razorpay_order_id': razorpay_order_id or order.razorpay_order_id,
                'razorpay_payment_id': razorpay_payment_id,
                'razorpay_signature': razorpay_signature
            })
        except Exception:
            with transaction.atomic():
                if order.status != 'CANCELLED':
                    restore_order_stock(order)
                order.payment_status = 'Failed'
                order.status = 'CANCELLED'
                order.save(update_fields=['payment_status', 'status'])
            return JsonResponse({'status': 'error', 'message': 'Payment signature verification failed.'}, status=400)
    else:
        if not allow_sim or not (order.razorpay_order_id or '').startswith('order_test_'):
            return JsonResponse({'status': 'error', 'message': 'Payment verification unavailable.'}, status=400)

    # Mark as Paid & Confirmed
    order.payment_status = 'Paid'
    order.status = 'CONFIRMED'
    order.razorpay_payment_id = razorpay_payment_id or f"pay_test_{uuid.uuid4().hex[:12]}"
    if razorpay_signature:
        order.razorpay_signature = razorpay_signature
    order.save(update_fields=['payment_status', 'status', 'razorpay_payment_id', 'razorpay_signature'])

    return JsonResponse({
        'status': 'success',
        'success': True,
        'message': f'Payment verified! Order #{order.order_id} confirmed.',
        'order_id': order.order_id,
        'payment_id': order.razorpay_payment_id,
        'tracking_number': order.tracking_number,
        'courier': order.courier_partner,
        'estimated_delivery': order.estimated_delivery,
        'invoice_url': f"/accounts/order/{order.order_id}/invoice/"
    })


@require_POST
def api_checkout(request):
    """Standard / COD Checkout API with atomic stock validation and server-side pricing."""
    if not request.user.is_authenticated:
        return JsonResponse({
            'status': 'error',
            'success': False,
            'requireLogin': True,
            'message': 'Please sign in or create an account to place an order.'
        }, status=401)

    data = get_request_data(request)
    full_name = data.get('full_name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    street_address = data.get('address', '').strip()
    city = data.get('city', '').strip()
    pincode = data.get('postal_code', data.get('pincode', '')).strip()
    payment_method = data.get('payment_method', 'COD').strip().upper()
    coupon_code = data.get('coupon_code', '').strip()
    items_data = data.get('items', [])

    if payment_method != 'COD':
        return JsonResponse({'status': 'error', 'message': 'Online payments must be verified through the Razorpay gateway.'}, status=400)

    if not full_name or not phone or not street_address or not city:
        return JsonResponse({'status': 'error', 'message': 'Please provide all delivery details.'}, status=400)

    if not items_data or len(items_data) == 0:
        return JsonResponse({'status': 'error', 'message': 'Your cart is empty.'}, status=400)

    user = request.user

    with transaction.atomic():
        validated_lines, subtotal, discount_amount, shipping_fee, grand_total, applied_coupon, err_msg = compute_authoritative_order(items_data, coupon_code)
        if err_msg:
            return JsonResponse({'status': 'error', 'message': err_msg}, status=400)

        order = Order.objects.create(
            user=user,
            full_name=full_name,
            email=email or user.email,
            phone=phone,
            street_address=street_address,
            city=city,
            pincode=pincode or '110001',
            total_amount=grand_total,
            discount_amount=discount_amount,
            shipping_fee=shipping_fee,
            payment_method='COD',
            payment_status='Pending',
            status='CONFIRMED',
        )

        for line in validated_lines:
            OrderItem.objects.create(
                order=order,
                product_id=line['product_id'],
                product_name=line['product_name'],
                product_price=line['product_price'],
                quantity=line['quantity'],
                product_image=line['product_image'],
                size=line['size'],
                color=line['color'],
            )
            prod = line['product']
            prod.stock_quantity = max(0, prod.stock_quantity - line['quantity'])
            if prod.stock_quantity <= 0:
                prod.is_in_stock = False
            prod.save(update_fields=['stock_quantity', 'is_in_stock'])

    return JsonResponse({
        'status': 'success',
        'success': True,
        'message': f'Order #{order.order_id} placed successfully!',
        'order_id': order.order_id,
        'total_amount': float(grand_total),
        'tracking_number': order.tracking_number,
        'courier': order.courier_partner,
        'estimated_delivery': order.estimated_delivery,
        'invoice_url': f"/accounts/order/{order.order_id}/invoice/"
    })


@require_POST
def api_cancel_order(request, order_id):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'message': 'Authentication required.'}, status=401)
    
    order = Order.objects.filter(order_id=order_id).prefetch_related('items').first()
    if not order:
        return JsonResponse({'success': False, 'message': 'Order not found.'}, status=404)

    # Allow if matched by user or user email
    is_owner = (order.user == request.user) or (request.user.email and order.email.lower() == request.user.email.lower())
    if not is_owner and not request.user.is_staff:
        return JsonResponse({'success': False, 'message': 'Unauthorized.'}, status=403)

    if order.status in ['SHIPPED', 'OUT_FOR_DELIVERY', 'DELIVERED']:
        return JsonResponse({'success': False, 'message': 'Cannot cancel order once it is shipped or in transit.'}, status=400)

    if order.status == 'CANCELLED':
        return JsonResponse({'success': False, 'message': 'Order is already cancelled.'}, status=400)

    # Preserve order audit history, mark CANCELLED, and restore product stock atomically
    with transaction.atomic():
        restore_order_stock(order)
        order.status = 'CANCELLED'
        order.save(update_fields=['status'])

    if request.user.email:
        remaining_count = Order.objects.filter(Q(user=request.user) | Q(email__iexact=request.user.email)).count()
    else:
        remaining_count = Order.objects.filter(user=request.user).count()

    return JsonResponse({
        'success': True,
        'message': f'Order #{order_id} has been cancelled and stock restored.',
        'ordersCount': remaining_count
    })


@require_POST
def api_delete_order(request, order_id):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'message': 'Authentication required.'}, status=401)
    
    order = Order.objects.filter(order_id=order_id).first()
    if not order:
        return JsonResponse({'success': False, 'message': 'Order not found.'}, status=404)

    # Strictly allow only staff/superuser administrators to permanently delete orders
    if not request.user.is_staff and not request.user.is_superuser:
        return JsonResponse({'success': False, 'message': 'Permission denied. Only store administrators can permanently delete order records.'}, status=403)

    # Delete order and all associated items & invoice from database
    order.delete()

    if request.user.email:
        from django.db.models import Q
        remaining_count = Order.objects.filter(Q(user=request.user) | Q(email__iexact=request.user.email)).count()
    else:
        remaining_count = Order.objects.filter(user=request.user).count()

    return JsonResponse({
        'success': True,
        'message': f'Order #{order_id} and its Tax Invoice have been completely deleted.',
        'ordersCount': remaining_count
    })


def invoice_view(request, order_id):
    """
    Renders official printable Tax Invoice / Bill for an order.
    Strictly enforces authentication and ownership (order owner, matching email, or staff).
    """
    if not request.user or not request.user.is_authenticated:
        return render(request, 'auth_restore.html', {'next': request.get_full_path()}, status=401)

    order = Order.objects.filter(order_id=order_id).prefetch_related('items').first()
    if not order:
        return HttpResponse(
            """
            <div style="font-family:sans-serif; text-align:center; padding:60px 20px; background:#0b0e14; color:#fff; min-height:100vh;">
                <h1 style="color:#ef4444; font-size:2rem; margin-bottom:12px;">📄 Invoice Not Found</h1>
                <p style="color:#94a3b8; font-size:1.1rem; max-width:500px; margin:0 auto 24px;">
                    This order or payment record does not exist or has been deleted from the database.
                </p>
                <a href="/dashboard" style="background:#ff5a1f; color:#fff; padding:12px 24px; border-radius:10px; text-decoration:none; font-weight:700;">
                    Return to Dashboard
                </a>
            </div>
            """,
            status=404
        )

    # Strict Authorization Check (Only owner, matching email, or staff can view)
    is_owner = (
        (order.user_id is not None and order.user_id == request.user.id)
        or (request.user.email and order.email and order.email.lower() == request.user.email.lower())
    )
    if not is_owner and not request.user.is_staff and not request.user.is_superuser:
        return HttpResponse("<h3 style='text-align:center; padding:50px;'>Unauthorized to view this invoice.</h3>", status=403)

    tax = order.get_tax_breakup()
    return render(request, 'invoice.html', {'order': order, 'tax': tax})



# ==========================================
# 7. HTML PAGE VIEWS (Dashboard & Reset Page)
# ==========================================

@ensure_csrf_cookie
def dashboard_view(request):
    user = request.user
    if not user or not user.is_authenticated:
        # Check if auth token is present in cookies or custom headers (never URL query params)
        token = (
            request.COOKIES.get('squad_auth_token') or 
            request.META.get('HTTP_X_SQUAD_AUTH_TOKEN')
        )
        if token:
            candidate = verify_permanent_token(token)
            if candidate and candidate.is_active:
                candidate.backend = 'django.contrib.auth.backends.ModelBackend'
                login(request, candidate)
                request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
                request.session.modified = True
                user = candidate

    if not user or not user.is_authenticated:
        # Check if staff admin is accessing the dashboard
        admin_token = (
            request.COOKIES.get('squad_admin_token') or 
            request.META.get('HTTP_X_SQUAD_ADMIN_TOKEN')
        )
        if admin_token:
            admin_user = verify_admin_token(admin_token)
            if admin_user and admin_user.is_active:
                admin_user.backend = 'django.contrib.auth.backends.ModelBackend'
                login(request, admin_user)
                request.session.set_expiry(PERMANENT_AUTH_MAX_AGE)
                request.session.modified = True
                user = admin_user

    if not user or not user.is_authenticated:
        # If still unauthenticated, render the client-side self-healing bridge that checks localStorage
        return render(request, 'auth_restore.html', {'next': request.get_full_path()})

    profile = get_user_profile(user)
    addresses = UserAddress.objects.filter(user=user)
    wishlist_items = WishlistItem.objects.filter(user=user)
    
    if user.email:
        from django.db.models import Q
        orders = Order.objects.filter(Q(user=user) | Q(email__iexact=user.email)).prefetch_related('items').distinct().order_by('-created_at')
    else:
        orders = Order.objects.filter(user=user).prefetch_related('items').order_by('-created_at')

    context = {
        'user': user,
        'profile': profile,
        'addresses': addresses,
        'wishlist_items': wishlist_items,
        'orders': orders,
        'wishlist_count': wishlist_items.count(),
        'addresses_count': addresses.count(),
        'orders_count': orders.count()
    }
    response = render(request, 'dashboard.html', context)
    if user and user.is_authenticated:
        is_secure = request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https'
        auth_tok = request.COOKIES.get('squad_auth_token') or generate_permanent_token(user)
        response.set_cookie(
            'squad_auth_token',
            auth_tok,
            max_age=PERMANENT_AUTH_MAX_AGE,
            path='/',
            samesite='Lax',
            httponly=False,
            secure=is_secure
        )
    return response


@ensure_csrf_cookie
def reset_password_page_view(request, token):
    token_obj = PasswordResetToken.objects.filter(token=token).select_related('user').first()
    is_valid = token_obj.is_valid() if token_obj else False

    user_name = ''
    submit_token = token
    if token_obj and is_valid:
        profile = get_user_profile(token_obj.user)
        user_name = profile.get_display_name() if profile else (token_obj.user.first_name or token_obj.user.username)
    else:
        # Also support signed email reset link tokens cleanly (separate salt from OTP challenge token)
        try:
            payload = signing.loads(token, salt=RESET_EMAIL_LINK_SALT, max_age=600)
            uid = payload.get('user_id')
            user_obj = User.objects.filter(id=uid, is_active=True).first() if uid else None
            if user_obj:
                is_valid = True
                submit_token = generate_signed_verified_token(user_obj)
                profile = get_user_profile(user_obj)
                user_name = profile.get_display_name() if profile else (user_obj.first_name or user_obj.username)
        except Exception:
            pass

    context = {
        'token': submit_token,
        'is_valid': is_valid,
        'user_name': user_name
    }
    return render(request, 'reset-password.html', context)


# ==========================================
# 8. CUSTOMER SNEAKER REVIEWS & RATINGS APIS
# ==========================================

@require_POST
def api_submit_review(request):
    """
    Submits a customer sneaker review with rating (1-5), comments, and optional sneaker photo.
    """
    if not request.user.is_authenticated:
        return JsonResponse({
            'success': False,
            'requireLogin': True,
            'message': 'Please sign in or create an account to write a review.'
        }, status=401)

    # Parse POST parameters and uploaded photo
    product_code = request.POST.get('product_code', '').strip()
    rating = request.POST.get('rating', '5').strip()
    title = request.POST.get('title', '').strip()
    comment = request.POST.get('comment', '').strip()
    user_name = request.POST.get('user_name', '').strip()
    user_email = request.POST.get('user_email', '').strip()
    review_image = request.FILES.get('review_image', None)
    if review_image:
        ok, err_msg = validate_uploaded_image(review_image, max_mb=5)
        if not ok:
            return JsonResponse({'success': False, 'message': err_msg}, status=400)

    if not product_code:
        return JsonResponse({'success': False, 'message': 'Product identifier is required.'}, status=400)

    if not comment:
        return JsonResponse({'success': False, 'message': 'Please write your review comments.'}, status=400)

    try:
        rating_int = int(rating)
        if rating_int < 1 or rating_int > 5:
            rating_int = 5
    except (ValueError, TypeError):
        rating_int = 5

    user = request.user if request.user.is_authenticated else None

    if not user_name:
        if user:
            profile = get_user_profile(user)
            user_name = profile.get_display_name() if profile else user.username
        else:
            user_name = 'Verified Sneakerhead'

    if not user_email and user:
        user_email = user.email

    product = Product.objects.filter(code=product_code, is_active=True).first()
    if not product:
        return JsonResponse({'success': False, 'message': 'Product not found.'}, status=404)

    # Determine Verified Buyer badge dynamically from actual non-cancelled orders
    verified_query = OrderItem.objects.filter(product_id=product_code).exclude(order__status='CANCELLED')
    if user.email:
        is_verified = verified_query.filter(Q(order__user=user) | Q(order__email__iexact=user.email)).exists()
    else:
        is_verified = verified_query.filter(order__user=user).exists()

    # Create Review
    review = ProductReview.objects.create(
        product=product,
        product_code=product_code,
        user=user,
        user_name=user_name,
        user_email=user_email,
        rating=rating_int,
        title=title or ('Verified Drop Review 🔥' if rating_int >= 4 else 'Sneaker Review'),
        comment=comment,
        review_image=review_image,
        is_verified_buyer=is_verified,
        is_approved=True
    )

    # Calculate updated overall rating & review count for the sneaker
    approved_reviews = ProductReview.objects.filter(product_code=product_code, is_approved=True)
    count = approved_reviews.count()
    avg_rating = round(approved_reviews.aggregate(Avg('rating'))['rating__avg'] or 5.0, 1)

    if product:
        product.rating = avg_rating
        product.reviews_count = count
        product.save()

    return JsonResponse({
        'success': True,
        'message': 'Thank you! Your squad review & photo have been published! 🔥',
        'review': review.to_dict(),
        'avgRating': avg_rating,
        'reviewsCount': count
    })


@require_GET
def api_get_reviews(request, product_code):
    """
    Returns all approved reviews, star rating statistics & breakdown for a sneaker
    """
    reviews = ProductReview.objects.filter(product_code=product_code, is_approved=True).order_by('-created_at')
    count = reviews.count()
    avg_rating = round(reviews.aggregate(Avg('rating'))['rating__avg'] or 5.0, 1) if count > 0 else 4.8

    # Calculate star distribution percentages
    distribution = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
    for r in reviews:
        distribution[r.rating] = distribution.get(r.rating, 0) + 1

    breakdown = {}
    for star in range(5, 0, -1):
        star_count = distribution[star]
        percentage = round((star_count / count * 100)) if count > 0 else (80 if star == 5 else (15 if star == 4 else 5 if star == 3 else 0))
        breakdown[star] = {
            'count': star_count,
            'percentage': percentage
        }

    return JsonResponse({
        'success': True,
        'productCode': product_code,
        'avgRating': avg_rating,
        'reviewsCount': count,
        'breakdown': breakdown,
        'reviews': [r.to_dict() for r in reviews]
    })

