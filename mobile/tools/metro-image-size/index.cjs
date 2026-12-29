"use strict";

const fs = require("node:fs");
const { imageSize } = require("image-size-v2");

// Metro 0.82 passes both buffers and filenames. Match the old reader's
// 512 KiB header limit when measuring a file during bundling.
module.exports = function getImageSize(input) {
  if (typeof input !== "string") return imageSize(input);
  const fd = fs.openSync(input, "r");
  try {
    const header = Buffer.alloc(Math.min(fs.fstatSync(fd).size, 512 * 1024));
    const length = fs.readSync(fd, header, 0, header.length, 0);
    return imageSize(header.subarray(0, length));
  } finally {
    fs.closeSync(fd);
  }
};
