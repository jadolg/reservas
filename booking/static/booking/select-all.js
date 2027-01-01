const update = (group) => {
  const [all, ...options] = group.querySelectorAll("input[type=checkbox]");
  const count = options.filter((option) => option.checked).length;
  all.checked = count > 0 && count === options.length;
  all.indeterminate = count > 0 && count < options.length;
};
// On the document, because rows can be added to the page later.
document.addEventListener("change", ({ target }) => {
  const group = target.closest("[data-select-all]");
  if (!group) return;
  const [all, ...options] = group.querySelectorAll("input[type=checkbox]");
  if (target === all) for (const option of options) option.checked = all.checked;
  update(group);
});
document.querySelectorAll("[data-select-all]").forEach(update);
