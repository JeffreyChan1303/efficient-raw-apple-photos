const original = document.querySelector("#original-size");
const mode = document.querySelector("#archive-mode");
const size = document.querySelector("#size-label");
const copy = document.querySelector("#estimated-copy");
const savings = document.querySelector("#estimated-savings");
const note = document.querySelector("#estimate-note");
const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const sampleRatio = 146426778 / 1955623629;

function updateEstimate() {
  const originalGB = original.valueAsNumber;
  size.textContent = `${format.format(originalGB)} GB`;
  if (mode.value === "archive-only") {
    copy.textContent = "Skipped";
    savings.textContent = "0 GB";
    note.textContent = "The archive keeps the full-quality original. Your existing Photos item stays as-is.";
    return;
  }
  const copyGB = originalGB * sampleRatio;
  note.textContent = "Viewing-copy estimates use one ProRes test clip. Actual savings vary.";
  copy.textContent = copyGB < 1
    ? `${Math.round(copyGB * 1000)} MB`
    : `${format.format(copyGB)} GB`;
  savings.textContent = `${format.format(originalGB - copyGB)} GB`;
}

original.addEventListener("input", updateEstimate);
mode.addEventListener("change", updateEstimate);
updateEstimate();
