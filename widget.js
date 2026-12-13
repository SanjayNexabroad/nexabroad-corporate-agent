(function () {
  "use strict";

  // Capture script attributes at load time (document.currentScript is null inside async callbacks)
  const currentScript = document.currentScript;
  const DEFAULT_API_BASE = "https://nexabroad-agent-api.onrender.com";
  const API_BASE =
    (currentScript && currentScript.getAttribute("data-api-base")) || DEFAULT_API_BASE;
  const WIDGET_KEY =
    (currentScript && currentScript.getAttribute("data-widget-key")) || "nexabroad-main";
  const HAS_EXPLICIT_KEY = Boolean(currentScript && currentScript.getAttribute("data-widget-key"));
  const API_URL = `${API_BASE.replace(/\/+$/, "")}/api/chat`;
  const CONFIG_URL = `${API_BASE.replace(/\/+$/, "")}/api/widget-config/${encodeURIComponent(WIDGET_KEY)}`;

  // Message conversation state
  const chatHistory = [];
  let isOpen = false;
  let isAwaitingResponse = false;

  // Dynamic widget config (defaults to Nexabroad)
  let widgetConfig = {
    active: true,
    brand_title: "Nexa AI Solutions Advisor",
    brand_subtitle: "Nexabroad AI Agent Specialist",
    primary_color: "#1A2B4C",
    accent_color: "#00A896",
    welcome_message:
      "Hello! Welcome to Nexabroad. What kind of business or organization are you looking to deploy a 24/7 AI Helpdesk or automation agent for?",
    white_label: false,
  };

  // Global references
  let messagesContainer = null;
  let chatInput = null;

  // Expose sendMessage so global listeners can trigger it
  async function sendMessage(textToSend) {
    const userText = (textToSend || "").trim();
    if (!userText || isAwaitingResponse) return;

    // Display user message in UI
    addMessage("user", userText);
    if (chatInput) {
      chatInput.value = "";
    }
    isAwaitingResponse = true;

    // Show typing indicator
    showTypingIndicator();

    try {
      const payload = {
        message: userText,
        history: chatHistory,
        widget_key: WIDGET_KEY,
      };

      const response = await fetch(API_URL, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify(payload),
      });

      if (!response.ok) {
        throw new Error(`Server returned status: ${response.status}`);
      }

      const data = await response.json();
      removeTypingIndicator();

      const botReply = data.reply || "Thank you for reaching out. Let me note that down.";
      addMessage("assistant", botReply);

      // Update conversation history for ongoing context
      chatHistory.push({ role: "user", content: userText });
      chatHistory.push({ role: "assistant", content: botReply });
    } catch (err) {
      console.error("Nexabroad Chat Error:", err);
      removeTypingIndicator();
      addMessage(
        "assistant",
        "I'm having trouble connecting right now. Please try again or email us directly at info@nexabroad.com."
      );
    } finally {
      isAwaitingResponse = false;
      scrollToBottom();
    }
  }

  // Format message text and intercept [Time Text](send:ISO_String)
  function formatMessageText(text) {
    if (!text) return "";

    let formatted = text;

    // Exact pattern replacement: [(.*?)]\(send:(.*?)\) -> <button class="chat-time-btn" data-time="$2">$1</button>
    const sendRegex = /\[(.*?)\]\(send:(.*?)\)/g;
    formatted = formatted.replace(sendRegex, '<button class="chat-time-btn" data-time="$2">$1</button>');

    // Standard markdown links: [Label](https://...)
    const standardLinkRegex = /\[([^\]]+)\]\((https?:\/\/[^\s\)]+)\)/g;
    formatted = formatted.replace(standardLinkRegex, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    // Auto-link remaining bare URLs that are not part of an attribute
    const bareUrlRegex = /(?<!href=["']|data-time=["'])(https?:\/\/[^\s<]+)/g;
    formatted = formatted.replace(bareUrlRegex, '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>');

    // Line breaks
    formatted = formatted.replace(/\n/g, "<br>");

    return formatted;
  }

  function addMessage(role, content) {
    if (!messagesContainer) return;
    const msgDiv = document.createElement("div");
    msgDiv.className = `nexa-message ${role}`;
    msgDiv.innerHTML = formatMessageText(content);
    messagesContainer.appendChild(msgDiv);
    scrollToBottom();
  }

  function showTypingIndicator() {
    if (!messagesContainer) return;
    const typingDiv = document.createElement("div");
    typingDiv.className = "nexa-typing";
    typingDiv.id = "nexa-typing-indicator";
    typingDiv.innerHTML = `
      <div class="nexa-dot"></div>
      <div class="nexa-dot"></div>
      <div class="nexa-dot"></div>
    `;
    messagesContainer.appendChild(typingDiv);
    scrollToBottom();
  }

  function removeTypingIndicator() {
    const indicator = document.getElementById("nexa-typing-indicator");
    if (indicator) {
      indicator.remove();
    }
  }

  function scrollToBottom() {
    if (messagesContainer) {
      messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }
  }

  // Global click event listener for .chat-time-btn
  document.addEventListener("click", function (e) {
    const btn = e.target.closest(".chat-time-btn");
    if (!btn) return;

    e.preventDefault();
    const timeValue = btn.getAttribute("data-time");
    if (!timeValue || isAwaitingResponse) return;

    // Disable the button to prevent duplicate submissions
    btn.disabled = true;

    // Also disable any sibling slot buttons in the same message
    const parentMsg = btn.closest(".nexa-message");
    if (parentMsg) {
      const siblings = parentMsg.querySelectorAll(".chat-time-btn");
      siblings.forEach(function (b) {
        b.disabled = true;
      });
    }

    // Trigger sendMessage with data-time value
    sendMessage(timeValue);
  });

  async function init() {
    // Fetch tenant config when an explicit data-widget-key is configured
    if (HAS_EXPLICIT_KEY) {
      try {
        const res = await fetch(CONFIG_URL);
        if (res.ok) {
          const remoteCfg = await res.json();
          if (remoteCfg.active === false) {
            // Silently hide widget when trial expired or subscription inactive
            return;
          }
          widgetConfig = Object.assign({}, widgetConfig, remoteCfg);
        }
      } catch (err) {
        console.warn("Nexabroad Widget Config fallback:", err);
      }
    }

    // Apply tenant theme colors cleanly
    if (widgetConfig.primary_color) {
      document.documentElement.style.setProperty("--nexa-navy", widgetConfig.primary_color);
    }
    if (widgetConfig.accent_color) {
      document.documentElement.style.setProperty("--nexa-teal", widgetConfig.accent_color);
      document.documentElement.style.setProperty("--nexa-teal-hover", widgetConfig.accent_color);
    }

    const avatarLetter = (widgetConfig.brand_title || "N").trim().charAt(0).toUpperCase() || "N";
    const badgeMarkup = widgetConfig.white_label
      ? ""
      : `<div class="nexa-badge">⚡ Powered by a <span>Nexabroad AI Agent</span></div>`;

    // 1. Build and inject HTML elements into DOM
    const widgetWrapper = document.createElement("div");
    widgetWrapper.id = "nexa-widget-root";

    widgetWrapper.innerHTML = `
      <!-- Floating Trigger Button -->
      <button id="nexa-chat-trigger" aria-label="Open Chat">
        <svg id="nexa-icon-open" viewBox="0 0 24 24">
          <path d="M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2zm0 14H6l-2 2V4h16v12z"/>
        </svg>
        <svg id="nexa-icon-close" viewBox="0 0 24 24" style="display: none;">
          <path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/>
        </svg>
      </button>

      <!-- Chat Container Window -->
      <div id="nexa-chat-container">
        <!-- Header -->
        <div class="nexa-header">
          <div class="nexa-header-info">
            <div class="nexa-avatar">${avatarLetter}</div>
            <div class="nexa-header-titles">
              <h4>${widgetConfig.brand_title}</h4>
              <p>${widgetConfig.brand_subtitle}</p>
            </div>
          </div>
          <button class="nexa-close-btn" id="nexa-close-btn" aria-label="Close Chat">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
              <path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/>
            </svg>
          </button>
        </div>

        <!-- Chat Messages -->
        <div class="nexa-messages" id="nexa-messages"></div>

        <!-- Input Area -->
        <form class="nexa-input-area" id="nexa-form">
          <input
            type="text"
            id="nexa-input"
            class="nexa-input"
            placeholder="Type your message..."
            autocomplete="off"
            required
          />
          <button type="submit" class="nexa-send-btn" id="nexa-send-btn" aria-label="Send Message">
            <svg viewBox="0 0 24 24">
              <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/>
            </svg>
          </button>
        </form>

        <!-- Powered By Badge -->
        ${badgeMarkup}
      </div>
    `;

    document.body.appendChild(widgetWrapper);

    // 2. Element references
    const triggerBtn = document.getElementById("nexa-chat-trigger");
    const closeBtn = document.getElementById("nexa-close-btn");
    const chatContainer = document.getElementById("nexa-chat-container");
    const chatForm = document.getElementById("nexa-form");
    chatInput = document.getElementById("nexa-input");
    messagesContainer = document.getElementById("nexa-messages");
    const iconOpen = document.getElementById("nexa-icon-open");
    const iconClose = document.getElementById("nexa-icon-close");

    // 3. Toggle Visibility
    function toggleChat() {
      isOpen = !isOpen;
      if (isOpen) {
        chatContainer.classList.add("active");
        iconOpen.style.display = "none";
        iconClose.style.display = "block";
        chatInput.focus();

        // Render initial greeting if empty
        if (messagesContainer.children.length === 0) {
          addMessage("assistant", widgetConfig.welcome_message);
        }
      } else {
        chatContainer.classList.remove("active");
        iconOpen.style.display = "block";
        iconClose.style.display = "none";
      }
    }

    triggerBtn.addEventListener("click", toggleChat);
    closeBtn.addEventListener("click", toggleChat);

    // 4. Handle Form Submission
    chatForm.addEventListener("submit", function (e) {
      e.preventDefault();
      sendMessage(chatInput.value);
    });
  }

  // Auto-initialize when DOM is ready
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
