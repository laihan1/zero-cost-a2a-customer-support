"use strict";

const byId = (id) => document.getElementById(id);
const buttons = [...document.querySelectorAll("[data-scenario]")];
const nodes = [...document.querySelectorAll("[data-agent]")];
const controls = {
  play: byId("play"),
  pause: byId("pause"),
  next: byId("next"),
  replay: byId("replay"),
  reset: byId("reset"),
};
const state = { scenario: "refund", step: -1, mode: "ready" };
const interval = 1600;
let timer = null;

function currentScenario() {
  return scenarios[state.scenario];
}

function buildTimeline() {
  const items = currentScenario().steps.map(({ text }) => {
    const item = document.createElement("li");
    const label = document.createElement("span");
    const description = document.createElement("p");
    label.className = "event-label";
    description.textContent = text;
    item.append(label, description);
    return item;
  });
  byId("timeline").replaceChildren(...items);
}

function render() {
  const scenario = currentScenario();
  const event = scenario.steps[state.step];
  const playing = state.mode === "playing";
  const complete = state.mode === "complete";
  const count = state.step + 1;

  for (const button of buttons) {
    button.disabled = false;
    button.setAttribute("aria-pressed", String(button.dataset.scenario === state.scenario));
  }
  byId("customer-message").textContent = scenario.message;
  byId("route").textContent = scenario.route.join(" → ");
  byId("response").textContent = complete ? scenario.response : "The response appears at the final step.";
  byId("response-note").textContent = scenario.note ?? "";
  byId("response-note").hidden = !complete || !scenario.note;

  for (const node of nodes) {
    const agent = node.dataset.agent;
    const onRoute = scenario.route.includes(agent);
    const active = event?.agents.includes(agent) ?? false;
    node.classList.toggle("on-route", onRoute);
    node.classList.toggle("active", active);
    node.querySelector("[data-node-state]").textContent = active ? "Current step" : onRoute ? "On route" : "Outside route";
  }
  const dependency = byId("dependency");
  dependency.hidden = state.scenario !== "refund";
  dependency.classList.toggle("active", event?.dependency === true);

  [...byId("timeline").children].forEach((item, index) => {
    const active = index === state.step;
    item.classList.toggle("current", active);
    item.classList.toggle("done", index < state.step);
    if (active) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
    const status = active ? (complete ? "Complete" : "Current") : index < state.step ? "Complete" : "Upcoming";
    item.querySelector(".event-label").textContent = `Simulated event · ${status}`;
  });

  byId("step-count").textContent = `Step ${count} of ${scenario.steps.length}`;
  byId("progress").max = scenario.steps.length;
  byId("progress").value = count;
  const announcements = {
    ready: "Ready to play.",
    playing: `Playing simulated step ${count}.`,
    paused: `Paused at step ${count}.`,
    manual: `Showing simulated step ${count}.`,
    complete: "Simulation complete. The response is available in Customer Chat.",
  };
  const status = byId("status");
  if (status.textContent !== announcements[state.mode]) status.textContent = announcements[state.mode];

  controls.play.disabled = playing || complete;
  controls.pause.disabled = !playing;
  controls.next.disabled = complete;
  controls.replay.disabled = state.step < 0;
  controls.reset.disabled = state.step < 0;
}

function cancelPlayback() {
  window.clearTimeout(timer);
  timer = null;
}

function advance(mode) {
  state.step += 1;
  state.mode = state.step === currentScenario().steps.length - 1 ? "complete" : mode;
  render();
}

function schedule() {
  timer = window.setTimeout(() => {
    timer = null;
    if (state.mode !== "playing") return;
    advance("playing");
    if (state.mode === "playing") schedule();
  }, interval);
}

function play() {
  if (state.mode === "playing" || state.mode === "complete") return;
  if (state.step < 0) advance("playing");
  else {
    state.mode = "playing";
    render();
  }
  if (state.mode === "playing") schedule();
}

function reset() {
  cancelPlayback();
  state.step = -1;
  state.mode = "ready";
  render();
}

for (const button of buttons) {
  button.addEventListener("click", () => {
    state.scenario = button.dataset.scenario;
    buildTimeline();
    reset();
  });
}
controls.play.addEventListener("click", play);
controls.pause.addEventListener("click", () => {
  cancelPlayback();
  state.mode = "paused";
  render();
});
controls.next.addEventListener("click", () => {
  if (state.mode === "complete") return;
  cancelPlayback();
  advance("manual");
});
controls.replay.addEventListener("click", () => {
  reset();
  play();
});
controls.reset.addEventListener("click", reset);

buildTimeline();
render();
