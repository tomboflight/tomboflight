"use strict";

const tar = require("tar-v8");

// Expo CLI 0.24 either passes a file or uses extract() as a pipeline
// destination. tar 8 reads an async iterable and renamed onentry to onEntry.
function extract({ onentry, ...options } = {}, files) {
  if (onentry) options.onEntry = onentry;
  if (options.file || options.input) return tar.extract(options, files);
  return async (input) => tar.extract({ ...options, input }, files);
}

module.exports = { ...tar, extract, x: extract };
