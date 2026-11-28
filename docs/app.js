(() => {
  "use strict";

  const body = document.body;
  const navToggle = document.querySelector("[data-nav-toggle]");
  const navClose = document.querySelector("[data-nav-close]");

  function setNavigationOpen(open) {
    body.classList.toggle("nav-open", open);
    navToggle?.setAttribute("aria-expanded", String(open));
    if (navToggle) {
      navToggle.textContent = open ? "Close" : "Menu";
    }
  }

  navToggle?.addEventListener("click", () => {
    setNavigationOpen(!body.classList.contains("nav-open"));
  });
  navClose?.addEventListener("click", () => setNavigationOpen(false));
  document.querySelectorAll(".section-nav a").forEach((link) => {
    link.addEventListener("click", () => setNavigationOpen(false));
  });
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      setNavigationOpen(false);
    }
  });

  const currentPage = body.dataset.page;
  if (currentPage) {
    document
      .querySelector(`[data-page-link="${CSS.escape(currentPage)}"]`)
      ?.setAttribute("aria-current", "page");
  }

  function inferCodeLanguage(code) {
    const block = code.closest(".command-block");
    const label = block?.querySelector(".command-label")?.textContent?.toLowerCase() ?? "";
    const text = code.textContent.trim();
    if (block?.classList.contains("lean-block")) {
      return "language-lean";
    }
    if (label.includes(".toml")) {
      return "language-toml";
    }
    if (label.includes("yaml") || label.includes("github actions")) {
      return "language-yaml";
    }
    if (label.includes(".json") || label.includes("json report") || /^[\[{]/.test(text)) {
      return "language-json";
    }
    if (block?.classList.contains("output-block")) {
      return "language-plaintext";
    }
    return "language-bash";
  }

  document.querySelectorAll(".command-block code").forEach((code) => {
    const hasLanguage = [...code.classList].some((name) =>
      name.startsWith("language-"),
    );
    if (!hasLanguage) {
      code.classList.add(inferCodeLanguage(code));
    }
    window.hljs?.highlightElement(code);
  });

  document.querySelectorAll(".table-wrap table").forEach((table) => {
    const headers = [...table.querySelectorAll("thead tr:first-child > th, thead tr:first-child > td")]
      .map((cell) => cell.textContent.replace(/\s+/g, " ").trim());
    table.querySelectorAll("tbody tr").forEach((row) => {
      [...row.children].forEach((cell, index) => {
        if (!(cell instanceof HTMLElement) || cell.matches('th[scope="row"]')) {
          return;
        }
        const label = headers[index];
        if (label) {
          cell.setAttribute("data-label", label);
        }
      });
    });
  });

  async function copyText(text, source) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {
        // Fall through to selection for local previews with denied clipboard access.
      }
    }
    const selection = window.getSelection();
    if (!selection) {
      return false;
    }
    const range = document.createRange();
    range.selectNodeContents(source);
    selection.removeAllRanges();
    selection.addRange(range);
    return false;
  }

  document.querySelectorAll(".command-block").forEach((block) => {
    const code = block.querySelector("code");
    if (!code) {
      return;
    }
    const button = document.createElement("button");
    button.className = "copy-button";
    button.type = "button";
    button.setAttribute("aria-label", "Copy this code");
    button.title = "Copy";
    button.append(document.createElement("span"));
    block.append(button);
    button.addEventListener("click", async () => {
      const copied = await copyText(code.textContent.trim(), code);
      button.classList.add(copied ? "copied" : "selected");
      button.setAttribute("aria-label", copied ? "Copied" : "Code selected");
      button.title = copied ? "Copied" : "Code selected";
      window.setTimeout(() => {
        button.classList.remove("copied", "selected");
        button.setAttribute("aria-label", "Copy this code");
        button.title = "Copy";
      }, 1400);
    });
  });

  const scrollRegions = [
    ...document.querySelectorAll(".command-block pre, .table-wrap, .plot, .system-figure"),
  ];
  function updateScrollableRegions() {
    scrollRegions.forEach((region) => {
      if (region.scrollWidth > region.clientWidth + 1) {
        region.tabIndex = 0;
      } else {
        region.removeAttribute("tabindex");
      }
    });
  }
  updateScrollableRegions();
  window.addEventListener("resize", updateScrollableRegions);

  const tocLinks = [...document.querySelectorAll(".on-this-page a")];
  const sections = tocLinks
    .map((link) => document.querySelector(link.getAttribute("href")))
    .filter(Boolean);
  if ("IntersectionObserver" in window && sections.length) {
    const linksById = new Map(
      tocLinks.map((link) => [link.getAttribute("href").slice(1), link]),
    );
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((left, right) => right.intersectionRatio - left.intersectionRatio)[0];
        if (!visible) {
          return;
        }
        tocLinks.forEach((link) => link.classList.remove("active"));
        linksById.get(visible.target.id)?.classList.add("active");
      },
      { rootMargin: "-12% 0px -72% 0px", threshold: [0, 0.1, 0.5] },
    );
    sections.forEach((section) => observer.observe(section));
  }
})();

(() => {
  const sizing = document.querySelector(".fleet-sizing");
  if (!sizing) return;
  const fields = [...sizing.querySelectorAll("input")];
  const capacity = document.getElementById("fleet-capacity");
  const script = document.getElementById("fleet-script");
  const preview = document.getElementById("fleet-node-preview");
  function draw(nodes, jobs, threads) {
    if (!preview) return;
    preview.replaceChildren();
    const shown = Math.min(nodes, 8);
    for (let i = 0; i < shown; i++) {
      const node = document.createElement("div"); node.className = "explorer-node";
      const title = document.createElement("strong"); title.textContent = `Node ${i + 1}`;
      const desc = document.createElement("span"); desc.textContent = `${jobs} slots · ${jobs * threads} CPUs`;
      const slots = document.createElement("div"); slots.className = "explorer-slots"; slots.setAttribute("aria-hidden", "true");
      for (let j = 0; j < Math.min(jobs, 12); j++) slots.append(document.createElement("i"));
      if (jobs > 12) { const more = document.createElement("small"); more.textContent = `+${jobs - 12}`; slots.append(more); }
      node.append(title, desc, slots); preview.append(node);
    }
    if (nodes > shown) { const more = document.createElement("div"); more.className = "explorer-node explorer-more"; more.textContent = `+${nodes - shown} more nodes`; preview.append(more); }
  }
  sizing.addEventListener("input", () => {
    if (fields.some(field => !field.value || !field.validity.valid)) {
      capacity.textContent = "Enter a whole number from 1 to 1024 in each field.";
      script.textContent = "";
      preview?.replaceChildren();
      return;
    }
    const [nodes, jobs, threads] = fields.map(field => field.valueAsNumber);
    draw(nodes, jobs, threads);
    capacity.textContent = `${nodes * jobs} compiler slots across ${nodes * jobs * threads} allocated CPUs.`;
    script.textContent = [
      "#!/bin/bash", `#SBATCH --nodes=${nodes}`, "#SBATCH --ntasks-per-node=1",
      `#SBATCH --cpus-per-task=${jobs * threads}`, "#SBATCH --time=00:30:00", "set -eu",
      `lev lakefleet build --jobs-per-node ${jobs} --threads-per-job ${threads}`,
      "lake --no-build build"
    ].join("\n");
    window.hljs?.highlightElement && (script.removeAttribute("data-highlighted"), window.hljs.highlightElement(script));
  });
})();
