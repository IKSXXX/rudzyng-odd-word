document.querySelector('[data-feedback]')?.focus();

document.addEventListener('keydown', (event) => {
  if (event.repeat || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.target.closest('input, textarea, select, [contenteditable]')) return;

  if (/^[1-6]$/.test(event.key)) {
    const option = document.querySelector(`[data-answer="${event.key}"]`);
    if (option) {
      event.preventDefault();
      option.click();
    }
  }
});
