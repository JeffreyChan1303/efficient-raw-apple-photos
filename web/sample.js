const videos = [
  { name: "Coastal inlet.mov", original: "1.96 GB", viewing: "146 MB", savings: "1.81 GB",
    recordedVersion: "sample-v014", id: "coastal-inlet" },
  { name: "City at dusk.mov", original: "4.84 GB", viewing: "385 MB", savings: "4.46 GB",
    recordedVersion: "sample-v026", id: "city-at-dusk" },
  { name: "Weekend hike.mov", original: "738 MB", viewing: "92 MB", savings: "646 MB",
    recordedVersion: null, id: "weekend-hike" },
];

const search = document.querySelector("#video-search");
const filter = document.querySelector("#backup-filter");
const table = document.querySelector("#sample-videos");
const empty = document.querySelector("#sample-empty");
const details = document.querySelector("#sample-details");
const title = document.querySelector("#sample-title");
const record = document.querySelector("#sample-record");
const recovery = document.querySelector("#sample-recovery");
let selectedId = videos[0].id;

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function archiveStatus(video) {
  return video.recordedVersion ? "S3 receipt recorded" : "Local archive only";
}

function showDetails(video) {
  details.hidden = !video;
  if (!video) return;
  title.textContent = video.name;
  const fields = [
    ["Original size", video.original],
    ["Viewing copy", video.viewing],
    ["Potential space savings", video.savings],
    ["S3 receipt", video.recordedVersion || "No receipt recorded"],
  ];
  record.replaceChildren(...fields.flatMap(([label, value]) => [element("dt", label), element("dd", value)]));
  recovery.textContent = video.recordedVersion
    ? "Recover from the local archive first. If it’s unavailable, use the recorded S3 version, then verify the restored file by checksum."
    : "Recover from the local archive to a new file, then verify it by checksum.";
}

function selectVideo(video) {
  selectedId = video.id;
  for (const button of table.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.videoId === selectedId));
  }
  showDetails(video);
}

function render() {
  const query = search.value.trim().toLowerCase();
  const visible = videos.filter((video) => video.name.toLowerCase().includes(query)
    && (filter.value === "all" || Boolean(video.recordedVersion) === (filter.value === "cloud")));
  const selected = visible.find((video) => video.id === selectedId) || visible[0];
  selectedId = selected?.id;
  table.replaceChildren(...visible.map((video) => {
    const name = document.createElement("th");
    name.scope = "row";
    const button = element("button", video.name);
    button.type = "button";
    button.dataset.videoId = video.id;
    button.setAttribute("aria-pressed", String(video.id === selectedId));
    button.addEventListener("click", () => selectVideo(video));
    name.append(button);
    const row = document.createElement("tr");
    row.append(name, element("td", video.original), element("td", archiveStatus(video)));
    return row;
  }));
  empty.hidden = visible.length !== 0;
  showDetails(selected);
}

search.addEventListener("input", render);
filter.addEventListener("change", render);
render();
