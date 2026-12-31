import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../grt_config.html", import.meta.url), "utf8");
const script = html.slice(html.indexOf("const SND_GROUP_LABELS"), html.indexOf("// --- Cellular LTE"));
const reply = (data) => ({ ok: true, json: async () => ({ ok: true, ...data }) });

function soundTab(fetch) {
  const elements = new Map();
  function element() {
    return {
      addEventListener(name, handler) { this[name] = handler; },
      appendChild() {}, dataset: {}, style: {}, classList: { toggle() {} },
    };
  }
  function get(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const document = { getElementById: get, querySelectorAll: () => [], createElement: element };
  const tab = vm.runInNewContext(script + "\n({ loadSoundState, saveSoundVolumes, playSoundPreview })",
    { document, fetch, clearTimeout, setTimeout, showToast() {} });
  function edit(id, value) {
    const slider = get("snd-" + id + "-range");
    slider.value = String(value);
    slider.input();
    return slider.change();
  }
  return { ...tab, get, edit };
}

test("slow first save cannot overwrite newer edits or send an untouched volume", async () => {
  const writes = [];
  let finish;
  const tab = soundTab(async (_, { body }) => {
    writes.push(JSON.parse(body));
    if (writes.length === 1) return new Promise(resolve => { finish = resolve; });
    return reply({ volume: 75, engage_volume: 80 });
  });
  const first = tab.edit("eng", 0);
  await tab.edit("eng", 60);
  await tab.edit("eng", 80);
  assert.deepEqual(writes, [{ engage_volume: 5 }]);
  finish(reply({ volume: 100, engage_volume: 5 }));
  await first;
  assert.deepEqual(writes, [{ engage_volume: 5 }, { engage_volume: 80 }]);
  assert.equal(tab.get("snd-vol-val").textContent, "75%");
  assert.equal(tab.get("snd-eng-val").textContent, "80%");
  assert.match(tab.get("snd-status-hint").textContent, /저장됨.*75%.*80%/);
});

test("existing mute is explicit, and a master edit does not overwrite it", async () => {
  const writes = [];
  const tab = soundTab(async (_, { body }) => {
    if (body) writes.push(JSON.parse(body));
    return reply({ volume: body ? 95 : 100, engage_volume: 0, files: [{name: "engage.wav", group: "engage", uses_engage_volume: true}] });
  });
  await tab.loadSoundState();
  assert.match(tab.get("snd-eng-val").textContent, /음소거/);
  await tab.playSoundPreview("engage.wav");
  assert.match(tab.get("snd-preview-info").textContent, /음소거/);
  await tab.edit("vol", 95);
  assert.deepEqual(writes, [{ volume: 95 }]);
  assert.equal(tab.get("snd-eng-range").value, "0");
});

test("a stale load cannot revert a save and a failed preview is visible", async () => {
  let finish;
  const tab = soundTab(async (url, { method }) => {
    if (!method) return new Promise(resolve => { finish = resolve; });
    if (url.endsWith("/play")) return { ok: false, json: async () => ({ error: "기기 스피커 재생 실패" }) };
    return reply({ volume: 100, engage_volume: 65 });
  });
  const reading = tab.loadSoundState();
  await tab.edit("eng", 65);
  finish(reply({ volume: 100, engage_volume: 0 }));
  await reading;
  assert.equal(tab.get("snd-eng-range").value, "65");
  await tab.playSoundPreview("prompt.wav");
  assert.match(tab.get("snd-preview-info").textContent, /기기 스피커 재생 실패/);
});

test("master volume slider previews audio_stopping.wav when available", async () => {
  const played = [];
  const origSetTimeout = globalThis.setTimeout;
  const tab = vm.runInNewContext(script + "\n({ loadSoundState, onSoundSliderChanged, getSelected: () => sndState.selectedFile })", {
    document: (() => {
      const map = new Map();
      const mk = () => ({
        checked: true,
        addEventListener(name, handler) { this[name] = handler; },
        appendChild() {}, dataset: {}, style: {}, classList: { toggle() {} },
      });
      return {
        getElementById(id) { if (!map.has(id)) map.set(id, mk()); return map.get(id); },
        querySelectorAll: () => [],
        createElement: mk,
      };
    })(),
    fetch: async (url, opts) => {
      if (url.endsWith("/play")) played.push(JSON.parse(opts.body).file);
      return reply({
        volume: 100,
        engage_volume: 50,
        files: [
          { name: "engage.wav", group: "engage", uses_engage_volume: true },
          { name: "audio_stopping.wav", group: "voice", uses_engage_volume: false },
        ],
      });
    },
    clearTimeout() {},
    setTimeout(fn) { return fn(); },
    showToast() {},
  });
  await tab.loadSoundState();
  assert.equal(tab.getSelected(), "audio_stopping.wav");
  tab.onSoundSliderChanged("engage_volume", 60);
  tab.onSoundSliderChanged("volume", 120);
  await new Promise((r) => origSetTimeout(r, 10));
  assert.deepEqual(played, ["engage.wav", "audio_stopping.wav"]);
  assert.equal(tab.getSelected(), "audio_stopping.wav");
});
