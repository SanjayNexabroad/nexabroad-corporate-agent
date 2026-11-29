(function () {
  "use strict";

  // Production Render API endpoint
  const API_URL = "https://nexabroad-agent-api.onrender.com/api/chat";

  // Message conversation state
  const chatHistory = [];
  let isOpen = false;
  let isAwaitingResponse = false;

  // Initial welcome message from Nexa
  const WELCOME_MESSAGE =
    "Hello! Welcome to Nexabroad. To ensure I connect you with the right solutions and team, are you inquiring on behalf of an Overseas Education / Study-Abroad Consultancy, or a K-12 School?";

  function init() {
    // 1. Build and inject HTML elements into DOM
    const widgetWrapper = document.createElement("div");
    widgetWrapper.id = "nexa-widget-root";

    widgetWrapper.innerHTML = `
      <!-- Floating Trigger Button -->
      <button id="nexa-chat-trigger" aria-label="Open Nexabroad Chat">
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
            <div class="nexa-avatar">N</div>
            <div class="nexa-header-titles">
              <h4>Nexa Solutions Advisor</h4>
              <p>Nexabroad Corporate Triage</p>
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
        <div class="nexa-badge">
          ⚡ Powered by a <span>Nexabroad AI Agent</span>
        </div>
      </div>
    `;

    document.body.appendChild(widgetWrapper);

    // 2. Element references
    const triggerBtn = document.getElementById("nexa-chat-trigger");
    const closeBtn = document.getElementById("nexa-close-btn");
    const chatContainer = document.getElementById("nexa-chat-container");
    const chatForm = document.getElementById("nexa-form");
    const chatInput = document.getElementById("nexa-input");
    const messagesContainer = document.getElementById("nexa-messages");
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
          addMessage("assistant", WELCOME_MESSAGE);
        }
      } else {
        chatContainer.classList.remove("active");
        iconOpen.style.display = "block";
        iconClose.style.display = "none";
      }
    }

    triggerBtn.addEventListener("click", toggleChat);
    closeBtn.addEventListener("click", toggleChat);

    // 4. Format and append message to UI
    function formatMessageText(text) {
      if (!text) return "";

      let formatted = text;

      // 1. Convert Markdown links with send: protocol into <button class="chat-time-btn" data-time="...">Time Text</button>
      // Matches both [Time Text](send:ISO_String) and [Time Text](send://ISO_String)
      const sendLinkRegex = /\[([^\]]+)\]\(\s*send:?\/?\/?([^)]+)\)/gi;
      formatted = formatted.replace(sendLinkRegex, function (match, timeText, isoString) {
        const cleanIso = isoString.trim();
        return `<button type="button" class="chat-time-btn" data-time="${cleanIso}">${timeText.trim()}</button>`;
      });

      // 2. Standard markdown links [Label](https://...)
      const standardLinkRegex = /\[([^\]]+)\]\((https?:\/\/[^\s\)]+)\)/gi;
      formatted = formatted.replace(standardLinkRegex, function (match, label, url) {
        return `<a href="${url.trim()}" target="_blank" rel="noopener noreferrer">${label.trim()}</a>`;
      });

      // 3. Auto-link remaining standalone URLs that aren't already inside HTML tags/attributes
      const rawUrlRegex = /(?<!href=["']|data-time=["'])(https?:\/\/[^\s<]+)/gi;
      formatted = formatted.replace(rawUrlRegex, function (url) {
        return `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`;
      });

      // 4. Convert newlines to line breaks for proper spacing
      formatted = formatted.replace(/\n/g, "<br>");

      return formatted;
    }

    function addMessage(role, content) {
      const msgDiv = document.createElement("div");
      msgDiv.className = `nexa-message ${role}`;
      msgDiv.innerHTML = formatMessageText(content);
      messagesContainer.appendChild(msgDiv);
      scrollToBottom();
    }

    // Intercept clicks on quick-reply time buttons (.chat-time-btn)
    messagesContainer.addEventListener("click", function (e) {
      const btn = e.target.closest(".chat-time-btn");
      if (!btn) return;

      e.preventDefault();
      const timePayload = btn.getAttribute("data-time");
      if (!timePayload || isAwaitingResponse) return;

      // Disable button immediately so it cannot be double-clicked
      btn.disabled = true;

      // Also disable sibling buttons in this message
      const parentMessage = btn.closest(".nexa-message");
      if (parentMessage) {
        const siblingButtons = parentMessage.querySelectorAll(".chat-time-btn");
        siblingButtons.forEach(function (button) {
          button.disabled = true;
          button.style.opacity = "0.5";
          button.style.cursor = "not-allowed";
        });
      }

      // Automatically trigger sending only the data-time value
      sendMessage(timePayload);
    });

    // 5. Typing indicator
    function showTypingIndicator() {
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
      messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }

    // 6. Send message workflow
    async function sendMessage(textToSend) {
      const userText = textToSend.trim();
      if (!userText || isAwaitingResponse) return;

      // Display user message in UI
      addMessage("user", userText);
      chatInput.value = "";
      isAwaitingResponse = true;

      // Show typing indicator
      showTypingIndicator();

      try {
        const payload = {
          message: userText,
          history: chatHistory,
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
          "I'm having trouble connecting right now. Please try again or email us directly at contact@nexabroad.com."
        );
      } finally {
        isAwaitingResponse = false;
        scrollToBottom();
      }
    }

    // Handle Form Submission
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
