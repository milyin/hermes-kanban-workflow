const slides = Array.from(document.querySelectorAll(".slide"));
const connections = Array.from(document.querySelectorAll(".connection"));
const controls = document.querySelector("nav");
const previous = document.querySelector("#previous");
const next = document.querySelector("#next");
const position = document.querySelector("#position");
let revealed = 0;

function currentSlide() {
  const match = slides.findIndex(slide => "#" + slide.id === location.hash);
  return Math.max(0, match);
}

function showSlide() {
  const current = currentSlide();
  const isBuild = slides[current].id === "connections";
  slides.forEach((slide, index) => {
    slide.hidden = index !== current;
  });
  connections.forEach((connection, index) => {
    connection.toggleAttribute("hidden", index >= revealed);
  });

  const buildCount = isBuild ? ` · Connection ${revealed}/${connections.length}` : "";
  position.value = `${current + 1} / ${slides.length}${buildCount}`;
  if (isBuild && revealed > 0) {
    position.setAttribute("aria-label", position.value + ". " + connections[revealed - 1].dataset.action);
  } else {
    position.removeAttribute("aria-label");
  }
  previous.textContent = isBuild && revealed > 0 ? "Hide connection" : "Previous";
  next.textContent = isBuild && revealed < connections.length ? "Reveal connection" : "Next";
  previous.disabled = current === 0;
  next.disabled = current === slides.length - 1;
}

function goTo(index) {
  const destination = slides[index];
  if (destination) location.hash = destination.id;
}

function step(direction) {
  const current = currentSlide();
  const nextCount = revealed + direction;
  if (slides[current].id === "connections" && nextCount >= 0 && nextCount <= connections.length) {
    revealed = nextCount;
    showSlide();
    return;
  }
  goTo(current + direction);
}

previous.onclick = () => step(-1);
next.onclick = () => step(1);
window.addEventListener("hashchange", showSlide);
window.addEventListener("keydown", event => {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  if (event.key === " " && event.target.closest("button")) return;
  if (event.key === "ArrowRight" || event.key === "PageDown" || event.key === " ") {
    event.preventDefault();
    step(1);
  } else if (event.key === "ArrowLeft" || event.key === "PageUp") {
    event.preventDefault();
    step(-1);
  } else if (event.key === "Home" || event.key === "End") {
    event.preventDefault();
    if (event.key === "Home") revealed = 0;
    goTo(event.key === "Home" ? 0 : slides.length - 1);
  }
});
controls.hidden = false;
showSlide();
