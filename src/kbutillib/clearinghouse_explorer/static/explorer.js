"use strict";

async function loadSection(section, url) {
  section.setAttribute("aria-busy", "true");
  try {
    const response = await fetch(url, {signal: AbortSignal.timeout(32000)});
    if (!response.ok) throw new Error(`Section returned HTTP ${response.status}`);
    section.innerHTML = await response.text();
    loadPending(section);
  } catch (error) {
    const message = document.createElement("p");
    message.className = "section-error";
    message.setAttribute("role", "status");
    message.textContent = error.name === "TimeoutError" ? "Section timed out." : error.message;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.dataset.load = url;
    retry.textContent = "Retry";
    section.replaceChildren(message, retry);
  } finally {
    section.removeAttribute("aria-busy");
  }
}

function loadPending(container) {
  for (const section of container.querySelectorAll("[data-src]")) {
    const url = section.dataset.src;
    delete section.dataset.src;
    loadSection(section, url);
  }
}

async function readJSON(url, options) {
  const response = await fetch(url, {...options, signal: AbortSignal.timeout(32000)});
  if (!response.ok) throw new Error(`Request returned HTTP ${response.status}`);
  return response.json();
}

async function runCheck(button) {
  const status = button.parentElement.querySelector("[role=status]");
  button.disabled = true;
  try {
    const {job_id} = await readJSON(button.dataset.run, {method: "POST"});
    while (true) {
      const job = await readJSON(`${button.dataset.jobs}/${encodeURIComponent(job_id)}`);
      status.textContent = job.status;
      if (job.status === "complete") {
        await loadSection(button.closest("section"), button.dataset.refresh);
        return;
      }
      if (job.status === "error") throw new Error(job.error);
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
  }
}

document.addEventListener("click", event => {
  const control = event.target.closest("[data-load], [data-run]");
  if (!control || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const section = control.closest("section");
  if (!section || section.getAttribute("aria-busy") === "true") return;
  event.preventDefault();
  if (control.dataset.run) runCheck(control);
  else loadSection(section, control.dataset.load);
});

loadPending(document);
