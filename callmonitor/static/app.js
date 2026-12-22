// Transcript timestamps seek the recording; the line being played is highlighted.
(() => {
  const audio = document.getElementById("audio");
  if (!audio) return;
  const lines = [...document.querySelectorAll(".transcript li")];

  document.querySelectorAll("button[data-seek]").forEach((button) => {
    button.addEventListener("click", () => {
      audio.currentTime = Number(button.dataset.seek);
      audio.play().catch(() => {});
    });
  });

  audio.addEventListener("timeupdate", () => {
    let current = null;
    for (const line of lines) {
      if (Number(line.dataset.start) <= audio.currentTime + 0.05) current = line;
    }
    for (const line of lines) {
      if (line === current) line.setAttribute("aria-current", "true");
      else line.removeAttribute("aria-current");
    }
  });
})();
