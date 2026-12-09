const original = document.querySelector("#original-size");
const size = document.querySelector("#size-label");
const copy = document.querySelector("#estimated-copy");
const savings = document.querySelector("#estimated-savings");
const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const sampleRatio = 146426778 / 1955623629;

function updateEstimate() {
  const originalGB = original.valueAsNumber;
  const copyGB = originalGB * sampleRatio;
  size.textContent = `${format.format(originalGB)} GB`;
  copy.textContent = copyGB < 1
    ? `${Math.round(copyGB * 1000)} MB`
    : `${format.format(copyGB)} GB`;
  savings.textContent = `${format.format(originalGB - copyGB)} GB`;
}

original.addEventListener("input", updateEstimate);
updateEstimate();
