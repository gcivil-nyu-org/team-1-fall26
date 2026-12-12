const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../static/events/event_ocr.js"),
    "utf8"
);

function loadOcrModule({
    createImageBitmapImpl,
    canvasToBlobImpl,
    offscreenConvertToBlobImpl,
    imageDecodeResult,
} = {}) {
    const context = {
        module: { exports: {} },
        exports: {},
        window: {},
        URL: {
            createObjectURL: () => "blob:mock-preview",
            revokeObjectURL: () => {},
        },
        Image: class MockImage {
            set src(val) {
                setTimeout(() => {
                    if (imageDecodeResult && imageDecodeResult.ok) {
                        this.naturalWidth = imageDecodeResult.width;
                        this.naturalHeight = imageDecodeResult.height;
                        if (this.onload) this.onload();
                    } else if (this.onerror) {
                        this.onerror(new Error("img decode error"));
                    }
                }, 0);
            }
        },
        Blob: class MockBlob {
            constructor(parts, opts) {
                this.size = opts && opts.size ? opts.size : parts.reduce((a, b) => a + (b.length || b.size || 0), 0);
                this.type = (opts && opts.type) || "";
            }
        },
        File: class MockFile {
            constructor(parts, name, opts) {
                this.name = name;
                this.type = (opts && opts.type) || "";
                this.size = parts.reduce((a, b) => a + (b.size || b.length || 0), 0);
            }
        },
        atob: (b64) => Buffer.from(b64, "base64").toString("binary"),
        document: {
            readyState: "loading",
            addEventListener() {},
            createElement(tag) {
                if (tag !== "canvas") return {};
                const ctx = {
                    fillStyle: "",
                    fillRect() {},
                    drawImage() {},
                };
                return {
                    width: 0,
                    height: 0,
                    getContext: () => ctx,
                    toBlob: canvasToBlobImpl
                        ? function (cb, mime, quality) {
                              canvasToBlobImpl(cb, mime, quality, this);
                          }
                        : function (cb, mime, quality) {
                              const size = Math.max(120000, Math.round(this.width * this.height * quality * 0.08));
                              cb({ size, type: mime });
                          },
                };
            },
        },
    };
    if (offscreenConvertToBlobImpl) {
        context.OffscreenCanvas = class MockOffscreenCanvas {
            constructor(width, height) {
                this.width = width;
                this.height = height;
            }
            getContext() {
                return { drawImage() {} };
            }
            convertToBlob(opts) {
                return offscreenConvertToBlobImpl(opts, this);
            }
        };
    }
    if (createImageBitmapImpl) {
        context.createImageBitmap = createImageBitmapImpl;
    }
    vm.runInNewContext(script, context);
    return context.module.exports;
}

test("validateRawFile accepts standard images, HEIC/HEIF, and enforces 50 MB raw cap", () => {
    const ocr = loadOcrModule();
    assert.equal(ocr.validateRawFile(null), "Choose an image file to scan.");
    assert.match(ocr.validateRawFile({ name: "empty.jpg", type: "image/jpeg", size: 0 }), /empty/);
    assert.match(
        ocr.validateRawFile({ name: "doc.pdf", type: "application/pdf", size: 1000 }),
        /Unsupported file type/
    );
    assert.match(
        ocr.validateRawFile({ name: "huge.jpg", type: "image/jpeg", size: 55 * 1024 * 1024 }),
        /max 50 MB/
    );
    assert.equal(ocr.validateRawFile({ name: "flyer.png", type: "image/png", size: 191 * 1024 }), null);
    assert.equal(ocr.validateRawFile({ name: "iphone.HEIC", type: "image/heic", size: 6 * 1024 * 1024 }), null);
});

test("computeTargetDimensions preserves aspect ratio under side and pixel limits", () => {
    const ocr = loadOcrModule();
    const landscape48mp = ocr.computeTargetDimensions(8064, 6048, 2400, 10_000_000);
    assert.equal(landscape48mp.width, 2400);
    assert.equal(landscape48mp.height, 1800);
    assert.equal(landscape48mp.resized, true);

    const portrait12mp = ocr.computeTargetDimensions(3024, 4032, 2400, 10_000_000);
    assert.equal(portrait12mp.width, 1800);
    assert.equal(portrait12mp.height, 2400);

    const small = ocr.computeTargetDimensions(1400, 1000, 2400, 10_000_000);
    assert.equal(small.resized, false);
});

test("prepareImageForOcr skips unnecessary compression for valid 191 KB and 1.5 MB flyers", async () => {
    let closed = false;
    const ocr = loadOcrModule({
        createImageBitmapImpl: async () => ({
            width: 1400,
            height: 1000,
            close() {
                closed = true;
            },
        }),
    });
    const flyer = { name: "leo_simple.png", type: "image/png", size: 191 * 1024 };
    const result = await ocr.prepareImageForOcr(flyer);
    assert.equal(result.compressed, false);
    assert.equal(result.uploadFile, flyer);
    assert.equal(closed, true);

    const illus = { name: "leo_illustrated.png", type: "image/png", size: Math.round(1.5 * 1024 * 1024) };
    const illusResult = await ocr.prepareImageForOcr(illus);
    assert.equal(illusResult.compressed, false);
    assert.equal(illusResult.uploadFile, illus);
});

test("prepareImageForOcr resizes and compresses 12 MP+ / 10 MB+ / 20 MB phone photos under 8 MB", async () => {
    let closedCount = 0;
    const ocr = loadOcrModule({
        createImageBitmapImpl: async () => ({
            width: 8064,
            height: 6048,
            close() {
                closedCount += 1;
            },
        }),
    });
    const hugeCam = { name: "IMG_4021.JPG", type: "image/jpeg", size: 20 * 1024 * 1024 };
    const result = await ocr.prepareImageForOcr(hugeCam);
    assert.equal(result.compressed, true);
    assert.equal(result.width, 2400);
    assert.equal(result.height, 1800);
    assert.ok(result.finalSize <= ocr.MAX_UPLOAD_BYTES);
    assert.equal(result.uploadFile.type, "image/jpeg");
    assert.equal(closedCount, 1);
});

test("prepareImageForOcr converts Safari-decoded HEIC and gives clear guidance when HEIC decode fails", async () => {
    const safariOcr = loadOcrModule({
        createImageBitmapImpl: async () => ({
            width: 3024,
            height: 4032,
            close() {},
        }),
    });
    const converted = await safariOcr.prepareImageForOcr({
        name: "IMG_1234.HEIC",
        type: "image/heic",
        size: 3 * 1024 * 1024,
    });
    assert.equal(converted.compressed, true);
    assert.equal(converted.uploadFile.name, "IMG_1234.jpg");
    assert.equal(converted.uploadFile.type, "image/jpeg");

    const chromeOcr = loadOcrModule({
        createImageBitmapImpl: async () => {
            throw new Error("cannot decode HEIC");
        },
        imageDecodeResult: { ok: false },
    });
    await assert.rejects(
        () =>
            chromeOcr.prepareImageForOcr({
                name: "IMG_1234.HEIC",
                type: "image/heic",
                size: 3 * 1024 * 1024,
            }),
        (err) => err.ocrClientCode === "heic_unsupported" && /Most Compatible \(JPEG\)/.test(err.message)
    );
});

test("prepareImageForOcr falls back to OffscreenCanvas when toBlob returns null and fails safely if still oversized", async () => {
    const fallbackOcr = loadOcrModule({
        createImageBitmapImpl: async () => ({ width: 4032, height: 3024, close() {} }),
        canvasToBlobImpl: (cb) => cb(null),
        offscreenConvertToBlobImpl: async (opts) => ({ size: 1024, type: (opts && opts.type) || "image/jpeg" }),
    });
    const ok = await fallbackOcr.prepareImageForOcr({
        name: "android.jpg",
        type: "image/jpeg",
        size: 12 * 1024 * 1024,
    });
    assert.equal(ok.compressed, true);
    assert.equal(ok.finalSize, 1024);

    const tooBigOcr = loadOcrModule({
        createImageBitmapImpl: async () => ({ width: 4032, height: 3024, close() {} }),
        canvasToBlobImpl: (cb, mime) => cb({ size: 12 * 1024 * 1024, type: mime }),
    });
    await assert.rejects(
        () =>
            tooBigOcr.prepareImageForOcr({
                name: "huge_uncompressible.png",
                type: "image/png",
                size: 15 * 1024 * 1024,
            }),
        (err) => err.ocrClientCode === "compression_too_large"
    );
});

test("classifyHttpFailure returns specific actionable messages for 403, 413, 429, 502/504, 503, and JSON errors", () => {
    const ocr = loadOcrModule();
    assert.match(ocr.classifyHttpFailure(413, null), /too large to upload/);
    assert.match(ocr.classifyHttpFailure(403, null), /permission/);
    assert.match(ocr.classifyHttpFailure(429, null), /busy or reached the rate limit/);
    assert.match(ocr.classifyHttpFailure(503, null), /unavailable on this server/);
    assert.match(ocr.classifyHttpFailure(504, null), /timed out/);
    assert.equal(
        ocr.classifyHttpFailure(500, { error_code: "ocr_failed", error: "Specific server msg" }),
        "Specific server msg"
    );
});
