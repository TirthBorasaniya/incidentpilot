"use strict";
(() => {
  const back = document.getElementById("back");
  const said = document.getElementById("said");
  let chosen = null;

  // on a wide screen only the right column moves, so the statement stays where it is
  function reveal(element, column) {
    if (getComputedStyle(column).position !== "sticky") {
      element.scrollIntoView({ block: "center" });
      return;
    }
    const box = column.getBoundingClientRect();
    const top = Math.max(box.top, 0);
    const height = Math.min(box.bottom, innerHeight) - top;
    column.scrollTop += element.getBoundingClientRect().top - top - height / 3;
  }

  function open(button) {
    const run = button.closest(".run");
    const step = document.getElementById(button.dataset.step);
    const statement = button.closest(".statement");
    const wanted = new Set(button.dataset.passages.split(" ").filter(Boolean));
    run.querySelectorAll(".on").forEach((element) => element.classList.remove("on"));
    chosen = button;
    statement?.classList.add("on");
    step.classList.add("on");
    step.open = true;
    const shared = (place) => [...(place?.querySelectorAll("[data-p]") || [])].filter((piece) =>
      piece.dataset.p.split(" ").some((number) => wanted.has(number)));
    const pieces = shared(step);
    [...pieces, ...shared(statement)].forEach((piece) => piece.classList.add("on"));
    reveal(pieces[0] || step, step.closest(".had"));
    back.hidden = false;
    said.textContent = `Step ${step.querySelector(".number").textContent} is open, ` +
      (pieces.length ? "with the same words marked." : "without shared words.");
  }

  function showCurrentRun() {
    const links = [...document.querySelectorAll("nav a")];
    const current = links.find((link) => link.hash === location.hash) || links[0];
    links.forEach((link) => link.removeAttribute("aria-current"));
    current?.setAttribute("aria-current", "true");
    back.hidden = true;
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-step]");
    if (button) open(button);
  });
  back.addEventListener("click", () => {
    chosen?.scrollIntoView({ block: "center" });
    chosen?.focus({ preventScroll: true });
    back.hidden = true;
  });
  addEventListener("hashchange", showCurrentRun);
  showCurrentRun();
})();
