"use strict";

// Run with node --test tools/compatibility.test.cjs after npm ci.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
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

test("Expo CLI finds assets through streaming and full glob searches", async () => {
  const { anyMatchAsync, everyMatchAsync } = require("@expo/cli/build/src/utils/glob");
  const options = { cwd: path.resolve(__dirname, "..", "assets") };
  assert.deepEqual(await anyMatchAsync("icon.*", options), ["icon.png"]);
  assert.ok((await everyMatchAsync("*.png", options)).includes("icon.png"));
});

for (const platform of ["android", "ios"]) {
  test(`Expo links native navigation modules for ${platform}`, () => {
    const cli = require.resolve("expo-modules-autolinking/bin/expo-modules-autolinking.js");
    const result = execFileSync(process.execPath, [
      cli, "react-native-config", "--json", "--platform", platform,
    ], { cwd: path.resolve(__dirname, ".."), encoding: "utf8", timeout: 30000 });
    const { dependencies } = JSON.parse(result);
    for (const name of ["react-native-screens", "react-native-safe-area-context"]) {
      const native = dependencies[name]?.platforms?.[platform];
      assert.ok(platform === "ios" ? native?.podspecPath : native?.packageImportPath,
        `Missing ${platform} configuration for ${name}`);
    }
  });
}

test("Xcode generates a native project identifier", () => {
  const project = require("xcode").project("fixture.pbxproj");
  project.hash = { project: { objects: {} } };
  assert.match(project.generateUuid(), /^[0-9A-F]{24}$/);
});

test("Expo dev launcher accepts valid and rejects invalid launch modes", () => {
  const { validateConfig } = require("expo-dev-launcher/plugin/build/pluginConfig");
  const config = { android: { launchMode: "launcher" }, ios: { launchMode: "most-recent" } };
  assert.deepEqual(validateConfig(config), config);
  assert.throws(() => validateConfig({ launchMode: "invalid" }), /Invalid expo-dev-launcher config/);
});

test("Expo Router identifies incompatible React Navigation versions", () => {
  const { doctor } = require("expo-router/build/doctor");
  const key = "@react-navigation/native";
  const check = (range) => doctor({ dependencies: { [key]: range } }, require.resolve(key), {});
  assert.deepEqual(check("^7.0.0"), []);
  assert.equal(check("^6.0.0")[0].packageName, key);
});

test("Babel and Metro minify JavaScript and retain source maps", async () => {
  const { transformSync } = require("@babel/core");
  const minify = require("metro-minify-terser");
  const filename = "fixture.js";
  const { code, map } = transformSync("export function inc(n) { return n + 1; }", {
    filename, configFile: false, babelrc: false, sourceMaps: true
  });
  const bundle = await minify({ filename, code, map, reserved: ["inc"], config: { module: true } });
  assert.match(bundle.code, /inc/);
  assert.deepEqual(bundle.map.sources, [filename]);
  assert.ok(bundle.map.mappings);
});
