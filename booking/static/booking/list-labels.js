// On small screens the lists are shown as cards, without the row of headings.
document.addEventListener("DOMContentLoaded", () => {
  const headings = [...document.querySelectorAll("#result_list thead th")];
  for (const row of document.querySelectorAll("#result_list .data-row"))
    [...row.children].forEach((cell, index) => {
      cell.dataset.label = headings[index]?.querySelector(".text")?.textContent.trim() ?? "";
      cell.classList.toggle("empty", cell.textContent.trim() === "-");
    });
});
