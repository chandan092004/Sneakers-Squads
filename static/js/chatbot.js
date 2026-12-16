/**
 * SNEAKER SQUAD - VANILLA JS CHATBOT CLIENT (chatbot.js)
 * -----------------------------------------------------
 * Handles floating widget toggling, message rendering, auto-scrolling,
 * suggestion chips, CSRF tokens, and product cards carousel.
 */

(function() {
  function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== '') {
      const cookies = document.cookie.split(';');
      for (let i = 0; i < cookies.length; i++) {
        const cookie = cookies[i].trim();
        if (cookie.substring(0, name.length + 1) === (name + '=')) {
          cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
          break;
        }
      }
    }
    return cookieValue;
  }

  function formatTime() {
    const now = new Date();
    return now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // Lightweight markdown-to-HTML parser for bot replies (XSS-safe)
  function parseMarkdown(text) {
    if (!text) return '';
    let parsed = escapeHtml(text)
      // Bold
      .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
      // Italic
      .replace(/\*(.*?)\*/g, '<em>$1</em>')
      // Inline Code
      .replace(/`(.*?)`/g, '<code>$1</code>')
      // Links [text](url) - allow relative or https/http only
      .replace(/\[(.*?)\]\(((?:\/|https?:\/\/)[^)\s]+)\)/g, '<a href="$2">$1</a>')
      // Markdown Tables
      .replace(/\|(.+)\|/g, function(match) {
        if (match.includes('---')) return '';
        const cells = match.split('|').filter(c => c.trim() !== '');
        const row = cells.map(c => `<td style="padding:4px 8px; border:1px solid rgba(255,255,255,0.1);">${c.trim()}</td>`).join('');
        return `<tr style="border-collapse:collapse;">${row}</tr>`;
      })
      // Newlines to <br>
      .replace(/\n/g, '<br>');

    if (parsed.includes('<tr>')) {
      parsed = `<table style="width:100%; border-collapse:collapse; margin:8px 0; font-size:0.8rem; background:rgba(0,0,0,0.25); border-radius:6px; overflow:hidden;">${parsed}</table>`;
    }
    return parsed;
  }

  document.addEventListener('DOMContentLoaded', () => {
    const launcher = document.getElementById('squad-chat-launcher');
    const chatWindow = document.getElementById('squad-chat-window');
    const closeBtn = document.getElementById('squad-chat-close');
    const form = document.getElementById('squad-chat-form');
    const input = document.getElementById('squad-chat-input');
    const body = document.getElementById('squad-chat-body');
    const chips = document.querySelectorAll('.chat-chip');

    if (!launcher || !chatWindow) return;

    // 1. Toggle Chat Window
    launcher.addEventListener('click', () => {
      chatWindow.classList.toggle('active');
      if (chatWindow.classList.contains('active')) {
        setTimeout(() => input && input.focus(), 200);
        scrollToBottom();
      }
    });

    if (closeBtn) {
      closeBtn.addEventListener('click', () => {
        chatWindow.classList.remove('active');
      });
    }

    // 2. Click Delegation for Action Buttons & Chips
    chatWindow.addEventListener('click', (e) => {
      const btn = e.target.closest('.chat-action-btn') || e.target.closest('.chat-chip');
      if (btn) {
        const text = btn.getAttribute('data-query') || btn.innerText.trim();
        if (text) {
          sendMessage(text);
        }
      }
    });

    // 3. Dynamic Rotating Placeholder
    const placeholderHints = [
      "Try: 'Nike shoes under 5000'...",
      "Try: 'Trending sneakers dikhao'...",
      "Try: 'Mera order status'...",
      "Try: 'Sabse saste kicks'...",
      "Try: 'White sneakers size 9'...",
      "Try: 'Koi discount coupon hai'...",
      "Try: 'Return policy kya hai'...",
      "Try: 'Size chart guide'..."
    ];
    let placeholderIdx = 0;
    setInterval(() => {
      if (input && document.activeElement !== input && !input.value) {
        placeholderIdx = (placeholderIdx + 1) % placeholderHints.length;
        input.setAttribute('placeholder', placeholderHints[placeholderIdx]);
      }
    }, 3200);

    // 4. Form Submit
    if (form) {
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        const text = input.value.trim();
        if (text) {
          sendMessage(text);
          input.value = '';
        }
      });
    }

    // Auto-scroll helper
    function scrollToBottom() {
      if (body) {
        body.scrollTop = body.scrollHeight;
      }
    }

    // Append Message to UI
    function appendMessage(sender, htmlContent, products = [], quickReplies = []) {
      const msgDiv = document.createElement('div');
      msgDiv.className = `chat-msg ${sender}`;

      let productsHTML = '';
      if (products && products.length > 0) {
        const cards = products.map(p => `
          <a href="${escapeHtml(p.url)}" class="chat-product-card" target="_blank">
            <img src="${escapeHtml(p.image || '/static/img/shoe-1.jpg')}" alt="${escapeHtml(p.name)}" class="chat-prod-thumb" onerror="this.src='/static/img/shoe-1.jpg'">
            <div class="chat-prod-info">
              <div class="chat-prod-title">${escapeHtml(p.name)}</div>
              <div class="chat-prod-meta">
                <span class="chat-prod-price">₹${Number(p.price || 0).toLocaleString('en-IN')}</span>
                <span class="chat-prod-rating"><i class="fa-solid fa-star"></i> ${escapeHtml(p.rating)}</span>
                <span style="color:#94a3b8;">${escapeHtml(p.brand)}</span>
              </div>
            </div>
            <i class="fa-solid fa-angle-right" style="color:var(--primary); font-size:0.8rem;"></i>
          </a>
        `).join('');
        productsHTML = `<div class="chat-product-carousel">${cards}</div>`;
      }

      let quickRepliesHTML = '';
      if (quickReplies && quickReplies.length > 0) {
        const pills = quickReplies.map(q => `
          <button type="button" class="chat-action-btn" data-query="${escapeHtml(q.query)}">${escapeHtml(q.label)}</button>
        `).join('');
        quickRepliesHTML = `<div class="chat-inline-actions">${pills}</div>`;
      }

      msgDiv.innerHTML = `
        <div class="msg-bubble">${htmlContent}${productsHTML}${quickRepliesHTML}</div>
        <span class="msg-time">${formatTime()}</span>
      `;
      body.appendChild(msgDiv);
      scrollToBottom();
    }

    // Show Typing Indicator
    function showTyping() {
      const typingDiv = document.createElement('div');
      typingDiv.className = 'chat-msg bot typing-indicator-msg';
      typingDiv.id = 'squad-chat-typing';
      typingDiv.innerHTML = `
        <div class="msg-bubble" style="padding:6px 12px;">
          <div class="chat-typing-dots">
            <span></span><span></span><span></span>
          </div>
        </div>
      `;
      body.appendChild(typingDiv);
      scrollToBottom();
    }

    function removeTyping() {
      const t = document.getElementById('squad-chat-typing');
      if (t) t.remove();
    }

    // Core Send Message Function
    async function sendMessage(text) {
      if (!text || !text.trim()) return;

      // 1. Render User Message (escaped for XSS safety)
      appendMessage('user', escapeHtml(text.trim()));

      // 2. Show Typing Dots
      showTyping();

      try {
        const csrftoken = getCookie('csrftoken') || '';
        const path = window.location.pathname.toLowerCase();
        let pageCtx = null;
        if (/(^|\/)(woman|women)(\/|$)/.test(path)) pageCtx = 'woman';
        else if (/(^|\/)(man|men)(\/|$)/.test(path)) pageCtx = 'man';
        else if (path.includes('accessor')) pageCtx = 'accessory';

        const res = await fetch('/chatbot/api/', {
          method: 'POST',
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrftoken
          },
          body: JSON.stringify({ message: text.trim(), page_context: pageCtx })
        });

        const data = await res.json();
        removeTyping();

        if (res.ok && data) {
          const parsedText = parseMarkdown(data.text || '');
          appendMessage('bot', parsedText, data.products || [], data.quick_replies || []);
        } else {
          appendMessage('bot', '⚠️ Server se connect karne me problem aayi. Kripya dobara try karein.');
        }
      } catch (err) {
        removeTyping();
        appendMessage('bot', '⚠️ Network offline ya slow connection hai. Kripya check karein.');
      }
    }

    // Expose helper globally
    window.squadChatSend = sendMessage;
  });
})();

