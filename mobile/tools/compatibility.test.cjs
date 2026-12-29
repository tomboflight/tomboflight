"use strict";

// Run with node --test tools/compatibility.test.cjs after npm ci.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

test("Metro measures the app icon by buffer and by filename", async () => {
  const { getAssetData, getAssetSize } = require("metro/src/Assets");
  const icon = path.join(__dirname, "..", "assets", "icon.png");
  const buffer = fs.readFileSync(icon);
  const expected = { width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20) };
  assert.deepEqual(getAssetSize("png", buffer, icon), expected);
  const { width, height } = await getAssetData(icon, "assets/icon.png", [], "android", "/assets");
  assert.deepEqual({ width, height }, expected);
});

test("Expo extracts local archives by file and pipeline, including its entry rename", async (t) => {
  const { extractLocalNpmTarballAsync } = require("@expo/cli/build/src/utils/npm");
  const tar = require("tar");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "expo-archive-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const source = path.join(tmp, "package");
  const file = path.join(tmp, "fixture.tgz");
  fs.mkdirSync(source);
  fs.writeFileSync(path.join(source, "gitignore"), "build/");
  fs.writeFileSync(path.join(source, "skip.txt"), "skip");
  await tar.create({ cwd: tmp, file, gzip: true }, ["package"]);

  const direct = path.join(tmp, "direct");
  fs.mkdirSync(direct);
  await tar.extract({ cwd: direct, file });
  assert.equal(fs.readFileSync(path.join(direct, "package", "gitignore"), "utf8"), "build/");

  const cwd = path.join(tmp, "stream");
  await extractLocalNpmTarballAsync(file, {
    cwd,
    filter: (entry) => !entry.endsWith("skip.txt"),
  });
  assert.deepEqual(fs.readdirSync(cwd), [".gitignore"]);
  assert.equal(fs.readFileSync(path.join(cwd, ".gitignore"), "utf8"), "build/");
});

test("Expo Router's query strings preserve spaces, Unicode and repeated keys", () => {
  const query = require("query-string");
  const params = { view: "Family Tree", tag: ["A+B", "Caf\u00e9"] };
  const encoded = query.stringify(params, { sort: false });
  assert.equal(encoded, "view=Family%20Tree&tag=A%2BB&tag=Caf%C3%A9");
  assert.deepEqual({ ...query.parse(encoded) }, params);
});
