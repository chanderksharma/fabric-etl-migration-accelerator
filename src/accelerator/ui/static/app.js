(function () {
  "use strict";

  const rootEl = document.documentElement;
  const savedTheme = localStorage.getItem("accelerator-theme");
  if (savedTheme === "dark" || savedTheme === "light") {
    rootEl.setAttribute("data-theme", savedTheme);
  }

  document.addEventListener("htmx:configRequest", function (event) {
    const token = document.body.getAttribute("data-csrf-token");
    if (token) {
      event.detail.headers["x-accelerator-token"] = token;
    }
  });

  function showStageRequestError(message) {
    const stage = document.getElementById("stage");
    if (!stage) return;
    let banner = stage.querySelector(".banner-htmx-error");
    if (!banner) {
      banner = document.createElement("div");
      banner.className = "banner banner-err banner-htmx-error";
      stage.prepend(banner);
    }
    banner.textContent = message;
    if (typeof banner.scrollIntoView === "function") {
      banner.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  function clearStageRequestError() {
    const stage = document.getElementById("stage");
    if (!stage) return;
    const banner = stage.querySelector(".banner-htmx-error");
    if (banner) {
      banner.remove();
    }
  }

  document.addEventListener("htmx:responseError", function (event) {
    const xhr = event.detail && event.detail.xhr;
    const status = xhr ? xhr.status : 0;
    const elt = event.detail && event.detail.elt;
    const rawText = xhr && xhr.responseText ? xhr.responseText : "";
    if (
      status === 403 &&
      rawText.includes("Browser session token is required") &&
      elt &&
      !elt.dataset.csrfRetried
    ) {
      elt.dataset.csrfRetried = "1";
      const expiredMessage =
        "Session expired after server restart. Reload the page and retry.";
      fetch("/api/session", { credentials: "same-origin" })
        .then(function (resp) {
          return resp.ok ? resp.json() : null;
        })
        .then(function (data) {
          if (data && data.token && window.htmx) {
            document.body.setAttribute("data-csrf-token", data.token);
            clearStageRequestError();
            window.htmx.trigger(elt, elt.tagName === "FORM" ? "submit" : "click");
            return;
          }
          showStageRequestError(expiredMessage);
        })
        .catch(function () {
          showStageRequestError(expiredMessage);
        });
      return;
    }
    if (elt && elt.dataset) {
      delete elt.dataset.csrfRetried;
    }
    let detail = "";
    if (rawText) {
      try {
        const parsed = JSON.parse(rawText);
        detail = parsed && parsed.detail ? String(parsed.detail) : "";
      } catch (_err) {
        detail = rawText.replace(/<[^>]+>/g, " ").trim().slice(0, 240);
      }
    }
    showStageRequestError(
      "Request failed" + (status ? " (HTTP " + status + ")" : "") + (detail ? ": " + detail : ".")
    );
  });

  document.addEventListener("htmx:sendError", function () {
    showStageRequestError(
      "Unable to reach the local accelerator server. Confirm the server is running and retry."
    );
  });

  document.addEventListener("htmx:afterSwap", function (event) {
    const target = event.detail && event.detail.target;
    const elt = event.detail && event.detail.elt;
    if (elt && elt.dataset) {
      delete elt.dataset.csrfRetried;
    }
    if (target && target.id === "stage") {
      const marker = target.querySelector("[data-page-nav]");
      if (marker) {
        window.setActiveNav(marker.getAttribute("data-page-nav"));
      }
      const capabilityMarker = target.querySelector(
        "[data-technical-details-supported]",
      );
      if (capabilityMarker) {
        const technicalNav = document.querySelector('.nav-btn[data-nav="technical"]');
        if (technicalNav) {
          technicalNav.hidden =
            capabilityMarker.getAttribute("data-technical-details-supported") !== "true";
        }
        const deploymentNav = document.querySelector('.nav-btn[data-nav="deployment"]');
        if (deploymentNav && capabilityMarker.hasAttribute("data-generation-supported")) {
          deploymentNav.hidden =
            capabilityMarker.getAttribute("data-generation-supported") !== "true";
        }
      }
    } else if (
      target &&
      (target.id === "deployment-preview-host" || target.id === "deployment-result-host")
    ) {
      clearStageRequestError();
      if (typeof target.scrollIntoView === "function") {
        target.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
  });

  window.toggleTheme = function () {
    const next = rootEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    rootEl.setAttribute("data-theme", next);
    localStorage.setItem("accelerator-theme", next);
  };

  window.setActiveNav = function (section) {
    document.querySelectorAll(".nav-btn[data-nav]").forEach(function (btn) {
      const active = btn.getAttribute("data-nav") === section;
      btn.classList.toggle("active", active);
      if (active) {
        btn.setAttribute("aria-current", "page");
      } else {
        btn.removeAttribute("aria-current");
      }
    });
  };

  document.addEventListener("DOMContentLoaded", function () {
    const active = document.querySelector(".nav-btn.active[data-nav]");
    if (active) {
      window.setActiveNav(active.getAttribute("data-nav"));
    }
  });

  window.setIntakeMethod = function (method) {
    document.querySelectorAll("[data-intake-panel]").forEach(function (panel) {
      panel.hidden = panel.getAttribute("data-intake-panel") !== method;
    });
  };

  window.syncIntakeSourceFamily = function (sourceFamily) {
    document.querySelectorAll(".intake-source-family-value").forEach(function (input) {
      input.value = sourceFamily;
    });
    const fileInput = document.getElementById("upload-files-input");
    if (fileInput) {
      const sourceSelect = document.getElementById("intake-source-family");
      const selectedOption =
        sourceSelect && sourceSelect.selectedIndex >= 0
          ? sourceSelect.options[sourceSelect.selectedIndex]
          : null;
      fileInput.setAttribute("accept", selectedOption?.dataset.accept || "");
      fileInput.value = "";
      const folderSupported = selectedOption?.dataset.folderSupported === "true";
      document.querySelectorAll("[data-folder-intake]").forEach(function (element) {
        element.hidden = !folderSupported;
      });
      const filesLabel = document.getElementById("intake-files-label");
      const filesDescription = document.getElementById("intake-files-description");
      const filesHeading = document.getElementById("intake-files-heading");
      if (filesLabel) {
        filesLabel.textContent = folderSupported ? "Files or folder" : "Upload file";
      }
      if (filesDescription) {
        filesDescription.textContent = folderSupported
          ? "Upload files, an archive, or select a folder"
          : "Upload an inventory workbook";
      }
      if (filesHeading) {
        filesHeading.textContent = folderSupported ? "Upload Files or Folder" : "Upload File";
      }
    }
  };

  window.closeDrawer = function () {
    const host = document.getElementById("drawer-host");
    if (host) {
      host.innerHTML = "";
    }
  };

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      window.closeDrawer();
    }
  });

  window.browseLocalFolder = async function (inputId) {
    const token = document.body.getAttribute("data-csrf-token") || "";
    try {
      const resp = await fetch("/api/snapshots/browse-folder", {
        method: "POST",
        headers: { "x-accelerator-token": token },
      });
      if (!resp.ok) {
        return;
      }
      const data = await resp.json();
      if (data && data.path) {
        const input = document.getElementById(inputId);
        if (input) {
          input.value = data.path;
        }
      }
    } catch (_err) {
      // Folder picker unavailable; user can type path directly.
    }
  };

  window.copyCodeBlock = function (elementId, buttonEl) {
    const pre = document.getElementById(elementId);
    if (!pre || !navigator.clipboard) {
      return;
    }
    navigator.clipboard.writeText(pre.textContent || "").then(function () {
      if (buttonEl) {
        const orig = buttonEl.textContent;
        buttonEl.textContent = "Copied";
        setTimeout(function () {
          buttonEl.textContent = orig;
        }, 1200);
      }
    });
  };

  let dagZoom = 1.0;
  let dagMatchIndex = -1;

  function applyDagZoom(nextZoom) {
    const svg = document.getElementById("source-dag-svg");
    if (!svg) return;
    dagZoom = Math.max(0.25, Math.min(2.5, nextZoom));
    const baseW = Number(svg.getAttribute("data-base-width") || 800);
    const baseH = Number(svg.getAttribute("data-base-height") || 360);
    svg.setAttribute("width", String(Math.round(baseW * dagZoom)));
    svg.setAttribute("height", String(Math.round(baseH * dagZoom)));
    const label = document.getElementById("dag-zoom-label");
    if (label) {
      label.textContent = Math.round(dagZoom * 100) + "%";
    }
  }

  window.dagZoomBy = function (delta) {
    applyDagZoom(dagZoom + delta);
  };

  window.dagZoomReset = function () {
    applyDagZoom(1.0);
  };

  window.dagZoomFit = function () {
    const svg = document.getElementById("source-dag-svg");
    const wrap = document.getElementById("source-dag-viewport");
    if (!svg || !wrap) return;
    const baseW = Number(svg.getAttribute("data-base-width") || 800);
    const baseH = Number(svg.getAttribute("data-base-height") || 360);
    const fitW = Math.max(100, wrap.clientWidth - 28) / baseW;
    const fitH = Math.max(100, wrap.clientHeight - 28) / baseH;
    applyDagZoom(Math.min(1.2, fitW, fitH));
  };

  window.selectDagNode = function (nodeEl) {
    if (!nodeEl) return;
    document.querySelectorAll("#source-dag-svg .dag-node.dag-selected").forEach(function (el) {
      el.classList.remove("dag-selected");
    });
    nodeEl.classList.add("dag-selected");
    const inspector = document.getElementById("dag-inspector");
    if (!inspector) return;
    try {
      const meta = JSON.parse(nodeEl.getAttribute("data-meta") || "{}");
      let html =
        "<strong>Tool #" +
        escapeHtml(meta.id) +
        " · " +
        escapeHtml(meta.label || meta.name) +
        "</strong>" +
        ' <span class="badge">' +
        escapeHtml(meta.name) +
        "</span>" +
        ' <span class="badge badge-info">' +
        escapeHtml(meta.target || meta.support) +
        "</span>";
      if (meta.disabled) {
        html += ' <span class="badge badge-warn">Disabled</span>';
      }
      html +=
        '<div style="color:var(--muted);margin-top:4px;">Plugin: <code>' +
        escapeHtml(meta.plugin || "") +
        "</code> · Mapping: " +
        escapeHtml(meta.mapping || meta.support || "") +
        "</div>";
      if (meta.expressions && meta.expressions.length) {
        html +=
          '<div style="margin-top:6px;"><strong>Expressions:</strong> <code>' +
          meta.expressions.map(escapeHtml).join(" | ") +
          "</code></div>";
      }
      if (meta.issues && meta.issues.length) {
        html +=
          '<div style="margin-top:6px;color:var(--err-fg);"><strong>Issues:</strong> ' +
          meta.issues.map(escapeHtml).join(" · ") +
          "</div>";
      }
      inspector.innerHTML = html;
    } catch (_err) {
      inspector.textContent = "Tool metadata unavailable.";
    }
  };

  window.findDagNode = function () {
    const input = document.getElementById("dag-search-input");
    const svg = document.getElementById("source-dag-svg");
    if (!input || !svg) return;
    const query = (input.value || "").trim().toLowerCase();
    const nodes = Array.from(svg.querySelectorAll(".dag-node"));
    const matches = query
      ? nodes.filter(function (n) {
          return (n.getAttribute("data-search") || "").indexOf(query) !== -1;
        })
      : [];
    const status = document.getElementById("dag-search-status");
    if (!matches.length) {
      if (status) status.textContent = query ? "No matching tools" : "";
      return;
    }
    dagMatchIndex = (dagMatchIndex + 1) % matches.length;
    const target = matches[dagMatchIndex];
    window.selectDagNode(target);
    target.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "nearest" });
    if (status) {
      status.textContent = "Match " + (dagMatchIndex + 1) + " of " + matches.length;
    }
  };

  window.updateDeliverySensitivity = function (totalEffortDays) {
    const teamEl = document.getElementById("plan-team-size");
    const allocEl = document.getElementById("plan-allocation");
    if (!teamEl || !allocEl) return;
    const team = Number(teamEl.value || 1);
    const alloc = Number(allocEl.value || 80);
    const fte = (team * alloc) / 100;
    const weeks = fte > 0 ? totalEffortDays / fte / 5 : 0;
    const teamVal = document.getElementById("plan-team-val");
    const allocVal = document.getElementById("plan-alloc-val");
    const fteVal = document.getElementById("plan-fte-val");
    const weeksVal = document.getElementById("plan-weeks-val");
    if (teamVal) teamVal.textContent = team + " people";
    if (allocVal) allocVal.textContent = alloc + "%";
    if (fteVal) fteVal.textContent = fte.toFixed(1) + " FTE";
    if (weeksVal) weeksVal.textContent = weeks.toFixed(1) + " weeks";
  };

  // Declarative handlers replace inline on* attributes so the CSP can forbid inline script.
  const actions = {
    "set-nav": function (_el, arg) {
      window.setActiveNav(arg);
    },
    "toggle-theme": function () {
      window.toggleTheme();
    },
    "set-intake-method": function (_el, arg) {
      window.setIntakeMethod(arg);
    },
    "sync-source-family": function (el) {
      window.syncIntakeSourceFamily(el.value);
    },
    "browse-folder": function (_el, arg) {
      window.browseLocalFolder(arg);
    },
    "copy-code": function (el, arg) {
      window.copyCodeBlock(arg, el);
    },
    "close-drawer": function () {
      window.closeDrawer();
    },
    "close-drawer-backdrop": function (el, _arg, event) {
      if (event.target === el) {
        window.closeDrawer();
      }
    },
    "find-dag-node": function () {
      window.findDagNode();
    },
    "dag-zoom-by": function (_el, arg) {
      window.dagZoomBy(Number(arg));
    },
    "dag-zoom-reset": function () {
      window.dagZoomReset();
    },
    "dag-zoom-fit": function () {
      window.dagZoomFit();
    },
    "select-dag-node": function (el) {
      window.selectDagNode(el);
    },
    "update-delivery-sensitivity": function (_el, arg) {
      window.updateDeliverySensitivity(Number(arg));
    },
  };

  function runAction(attribute, event) {
    const origin = event.target;
    if (!origin || typeof origin.closest !== "function") return;
    const el = origin.closest("[" + attribute + "]");
    if (!el) return;
    const handler = actions[el.getAttribute(attribute)];
    if (handler) {
      handler(el, el.getAttribute("data-action-arg"), event);
    }
  }

  document.addEventListener("click", function (event) {
    runAction("data-action", event);
  });

  document.addEventListener("change", function (event) {
    runAction("data-change-action", event);
  });

  document.addEventListener("input", function (event) {
    runAction("data-input-action", event);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter") return;
    const origin = event.target;
    if (origin && typeof origin.closest === "function" && origin.closest("[data-enter-action]")) {
      event.preventDefault();
      runAction("data-enter-action", event);
    }
  });

  document.addEventListener("htmx:afterRequest", function (event) {
    const elt = event.detail && event.detail.elt;
    const section = elt && elt.getAttribute && elt.getAttribute("data-after-request-nav");
    if (section) {
      window.closeDrawer();
      window.setActiveNav(section);
    }
  });

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }
})();
