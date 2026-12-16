(function (root) {
    "use strict";

    const DIRECT_MIME_TYPES = new Set([
        "image/jpeg",
        "image/jpg",
        "image/pjpeg",
        "image/png",
        "image/webp",
    ]);
    const HEIC_MIME_TYPES = new Set([
        "image/heic",
        "image/heif",
        "image/heic-sequence",
        "image/heif-sequence",
    ]);
    const ALLOWED_DIRECT_EXTENSIONS = /\.(jpe?g|png|webp)$/i;
    const HEIC_EXTENSIONS = /\.(heic|heif)$/i;
    const ALLOWED_RAW_EXTENSIONS = /\.(jpe?g|png|webp|heic|heif)$/i;

    const MAX_RAW_INPUT_BYTES = 50 * 1024 * 1024;
    const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;
    const SKIP_COMPRESS_BYTES = Math.floor(3.5 * 1024 * 1024);
    const OCR_TARGET_MAX_SIDE = 2400;
    const MAX_UPLOAD_PIXELS = 10_000_000;
    const SIDE_LADDER = [2400, 2000, 1600, 1280, 1024];
    const QUALITY_LADDER = [0.9, 0.82, 0.72, 0.62];

    const FIELD_SELECTORS = {
        title: { wrap: ".field-title", input: '[name="title"]', label: "event title" },
        date: { wrap: ".field-date", input: '[name="date"]', label: "start date" },
        start_time: {
            wrap: ".field-start-time",
            input: '[name="start_time"]',
            label: "start time",
        },
        end_date: {
            wrap: ".field-end-date",
            input: '[name="end_date"]',
            label: "end date",
        },
        end_time: {
            wrap: ".field-end-time",
            input: '[name="end_time"]',
            label: "end time",
        },
        location: {
            wrap: ".field-location",
            input: '[name="location"]',
            label: "location",
        },
    };

    function formatFileSize(bytes) {
        if (!bytes || bytes < 1024) return (bytes || 0) + " B";
        if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + " KB";
        return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    }

    function readCookie(name) {
        const prefix = name + "=";
        const cookies = document.cookie ? document.cookie.split(";") : [];
        for (let i = 0; i < cookies.length; i += 1) {
            const cookie = cookies[i].trim();
            if (cookie.startsWith(prefix)) {
                return decodeURIComponent(cookie.slice(prefix.length));
            }
        }
        return "";
    }

    function isHeicFile(file) {
        if (!file) return false;
        const mime = (file.type || "").split(";")[0].trim().toLowerCase();
        if (HEIC_MIME_TYPES.has(mime)) return true;
        return Boolean(file.name && HEIC_EXTENSIONS.test(file.name));
    }

    function validateRawFile(file) {
        if (!file) return "Choose an image file to scan.";
        if (file.size === 0) {
            return (
                "This image file appears to be empty. " +
                "Choose a different photo or enter the event manually."
            );
        }
        if (file.size > MAX_RAW_INPUT_BYTES) {
            return (
                "This photo is too large to process in your browser (max 50 MB). " +
                "Try cropping closer to the event details or choosing a smaller photo."
            );
        }

        const mime = (file.type || "").split(";")[0].trim().toLowerCase();
        const extOk = file.name ? ALLOWED_RAW_EXTENSIONS.test(file.name) : false;
        const mimeOk = mime
            ? DIRECT_MIME_TYPES.has(mime) || HEIC_MIME_TYPES.has(mime)
            : false;

        if ((mime && !mimeOk) || (!mime && !extOk)) {
            return (
                "Unsupported file type. Please choose a JPG, JPEG, PNG, WebP, or " +
                "compatible phone camera photo."
            );
        }
        return null;
    }

    function computeTargetDimensions(width, height, maxSide, maxPixels) {
        const w = Math.max(1, Math.round(width || 1));
        const h = Math.max(1, Math.round(height || 1));
        const sideCap = maxSide || OCR_TARGET_MAX_SIDE;
        const pixelCap = maxPixels || MAX_UPLOAD_PIXELS;

        let scale = 1;
        const longest = Math.max(w, h);
        if (longest > sideCap) {
            scale = Math.min(scale, sideCap / longest);
        }
        const scaledPixels = Math.round(w * scale) * Math.round(h * scale);
        if (scaledPixels > pixelCap) {
            scale = Math.min(scale, Math.sqrt(pixelCap / (w * h)));
        }

        const targetWidth = Math.max(1, Math.round(w * scale));
        const targetHeight = Math.max(1, Math.round(h * scale));
        return {
            width: targetWidth,
            height: targetHeight,
            resized: targetWidth !== w || targetHeight !== h,
        };
    }

    function shouldKeepOriginal(file, width, height) {
        if (!file || isHeicFile(file)) return false;
        const mime = (file.type || "").split(";")[0].trim().toLowerCase();
        const directFormat = mime
            ? DIRECT_MIME_TYPES.has(mime)
            : Boolean(file.name && ALLOWED_DIRECT_EXTENSIONS.test(file.name));
        if (!directFormat) return false;
        if (file.size > SKIP_COMPRESS_BYTES) return false;
        if (!width || !height) return false;
        return (
            Math.max(width, height) <= OCR_TARGET_MAX_SIDE &&
            width * height <= MAX_UPLOAD_PIXELS
        );
    }

    function buildOutputFileName(originalName, outputMime) {
        const base = (originalName || "camera-photo")
            .replace(/\.[^.]+$/, "")
            .trim();
        const safeBase = base || "camera-photo";
        const ext = outputMime === "image/webp" ? ".webp" : ".jpg";
        return safeBase + ext;
    }

    function wrapCompressedBlob(blob, originalName) {
        const outName = buildOutputFileName(originalName, blob.type || "image/jpeg");
        if (typeof File === "function") {
            try {
                return new File([blob], outName, {
                    type: blob.type || "image/jpeg",
                    lastModified: Date.now(),
                });
            } catch (e) {
                // Fall back to Blob if File constructor fails on older WebViews.
            }
        }
        try {
            blob.name = outName;
        } catch (e) {
            // Ignore readonly name property.
        }
        return blob;
    }

    function canvasToBlobWithFallback(canvas, mime, quality) {
        function offscreenFallback() {
            if (typeof OffscreenCanvas !== "function") {
                return Promise.reject(new Error("encode_failed"));
            }
            try {
                const offscreen = new OffscreenCanvas(canvas.width, canvas.height);
                const offCtx = offscreen.getContext("2d");
                if (!offCtx || typeof offscreen.convertToBlob !== "function") {
                    return Promise.reject(new Error("encode_failed"));
                }
                offCtx.drawImage(canvas, 0, 0);
                return offscreen.convertToBlob({ type: mime, quality }).then((blob) => {
                    if (!blob) throw new Error("encode_failed");
                    return blob;
                });
            } catch (err) {
                return Promise.reject(err);
            }
        }

        if (typeof canvas.toBlob === "function") {
            return new Promise((resolve, reject) => {
                try {
                    canvas.toBlob(
                        (blob) => {
                            if (blob) {
                                resolve(blob);
                                return;
                            }
                            offscreenFallback().then(resolve, reject);
                        },
                        mime,
                        quality
                    );
                } catch (err) {
                    offscreenFallback().then(resolve, reject);
                }
            });
        }
        return offscreenFallback();
    }

    function decodeViaImageElement(file) {
        return new Promise((resolve, reject) => {
            const url = URL.createObjectURL(file);
            const img = new Image();
            img.onload = () => {
                const width = img.naturalWidth || img.width || 0;
                const height = img.naturalHeight || img.height || 0;
                if (!width || !height) {
                    URL.revokeObjectURL(url);
                    reject(new Error("decode_empty"));
                    return;
                }
                resolve({
                    source: img,
                    width,
                    height,
                    cleanup() {
                        img.src = "";
                        URL.revokeObjectURL(url);
                    },
                });
            };
            img.onerror = () => {
                URL.revokeObjectURL(url);
                reject(new Error("decode_failed"));
            };
            img.src = url;
        });
    }

    async function decodeImageSafely(file) {
        if (typeof createImageBitmap === "function") {
            try {
                const bitmap = await createImageBitmap(file, {
                    imageOrientation: "from-image",
                });
                if (bitmap && bitmap.width > 0 && bitmap.height > 0) {
                    return {
                        source: bitmap,
                        width: bitmap.width,
                        height: bitmap.height,
                        cleanup() {
                            if (typeof bitmap.close === "function") bitmap.close();
                        },
                    };
                }
                if (bitmap && typeof bitmap.close === "function") bitmap.close();
            } catch (err) {
                try {
                    const plainBitmap = await createImageBitmap(file);
                    if (plainBitmap && plainBitmap.width > 0 && plainBitmap.height > 0) {
                        return {
                            source: plainBitmap,
                            width: plainBitmap.width,
                            height: plainBitmap.height,
                            cleanup() {
                                if (typeof plainBitmap.close === "function") {
                                    plainBitmap.close();
                                }
                            },
                        };
                    }
                    if (plainBitmap && typeof plainBitmap.close === "function") {
                        plainBitmap.close();
                    }
                } catch (err2) {
                    // Fall back to Image element decoder.
                }
            }
        }
        return decodeViaImageElement(file);
    }

    async function prepareImageForOcr(file) {
        const rawErr = validateRawFile(file);
        if (rawErr) {
            const error = new Error(rawErr);
            error.ocrClientCode = "invalid_raw_file";
            throw error;
        }

        let decoded;
        try {
            decoded = await decodeImageSafely(file);
        } catch (err) {
            if (isHeicFile(file)) {
                const heicErr = new Error(
                    "This browser cannot convert HEIC/HEIF photos automatically. " +
                        "Switch your phone camera to Most Compatible (JPEG), take a screenshot, " +
                        "or upload a JPG, PNG, or WebP image."
                );
                heicErr.ocrClientCode = "heic_unsupported";
                throw heicErr;
            }
            if (file.size <= MAX_UPLOAD_BYTES && !isHeicFile(file)) {
                return {
                    uploadFile: file,
                    compressed: false,
                    originalSize: file.size,
                    finalSize: file.size,
                    width: null,
                    height: null,
                };
            }
            const decodeErr = new Error(
                "We couldn't decode that photo in your browser. " +
                    "Try choosing a standard JPG or PNG image, or enter the event manually."
            );
            decodeErr.ocrClientCode = "decode_failed";
            throw decodeErr;
        }

        const canvas = document.createElement("canvas");
        try {
            if (shouldKeepOriginal(file, decoded.width, decoded.height)) {
                return {
                    uploadFile: file,
                    compressed: false,
                    originalSize: file.size,
                    finalSize: file.size,
                    width: decoded.width,
                    height: decoded.height,
                };
            }

            const ctx = canvas.getContext("2d", { alpha: false });
            if (!ctx) {
                if (file.size <= MAX_UPLOAD_BYTES && !isHeicFile(file)) {
                    return {
                        uploadFile: file,
                        compressed: false,
                        originalSize: file.size,
                        finalSize: file.size,
                        width: decoded.width,
                        height: decoded.height,
                    };
                }
                const ctxErr = new Error(
                    "Your browser couldn't prepare this photo for scanning. " +
                        "Try choosing a smaller JPG or PNG image."
                );
                ctxErr.ocrClientCode = "canvas_unavailable";
                throw ctxErr;
            }

            let bestBlob = null;
            let bestDims = null;
            const mimeCandidates = ["image/jpeg", "image/webp"];

            for (let s = 0; s < SIDE_LADDER.length; s += 1) {
                const dims = computeTargetDimensions(
                    decoded.width,
                    decoded.height,
                    SIDE_LADDER[s],
                    MAX_UPLOAD_PIXELS
                );
                canvas.width = dims.width;
                canvas.height = dims.height;
                ctx.fillStyle = "#ffffff";
                ctx.fillRect(0, 0, dims.width, dims.height);
                ctx.drawImage(decoded.source, 0, 0, dims.width, dims.height);

                for (let q = 0; q < QUALITY_LADDER.length; q += 1) {
                    const quality = QUALITY_LADDER[q];
                    for (let m = 0; m < mimeCandidates.length; m += 1) {
                        const targetMime = mimeCandidates[m];
                        let blob = null;
                        try {
                            blob = await canvasToBlobWithFallback(
                                canvas,
                                targetMime,
                                quality
                            );
                        } catch (encErr) {
                            continue;
                        }
                        if (blob && (!bestBlob || blob.size < bestBlob.size)) {
                            bestBlob = blob;
                            bestDims = dims;
                        }
                        if (blob && blob.size <= MAX_UPLOAD_BYTES) {
                            const wrapped = wrapCompressedBlob(blob, file.name);
                            return {
                                uploadFile: wrapped,
                                compressed: true,
                                originalSize: file.size,
                                finalSize: wrapped.size,
                                width: dims.width,
                                height: dims.height,
                            };
                        }
                        // Only try WebP if JPEG encode failed or exceeded upload limit on lowest quality.
                        if (targetMime === "image/jpeg" && q < QUALITY_LADDER.length - 1) {
                            break;
                        }
                    }
                }
            }

            if (bestBlob && bestBlob.size <= MAX_UPLOAD_BYTES) {
                const wrapped = wrapCompressedBlob(bestBlob, file.name);
                return {
                    uploadFile: wrapped,
                    compressed: true,
                    originalSize: file.size,
                    finalSize: wrapped.size,
                    width: bestDims ? bestDims.width : decoded.width,
                    height: bestDims ? bestDims.height : decoded.height,
                };
            }

            const compErr = new Error(
                "This photo is still too large after automatic optimization (max 8 MB). " +
                    "Try cropping closer to the event details or taking a standard photo."
            );
            compErr.ocrClientCode = "compression_too_large";
            throw compErr;
        } finally {
            if (decoded && typeof decoded.cleanup === "function") {
                decoded.cleanup();
            }
            canvas.width = 0;
            canvas.height = 0;
        }
    }

    function classifyHttpFailure(status, data) {
        if (data && (data.message || data.error)) {
            return data.message || data.error;
        }
        if (status === 413) {
            return (
                "This image is too large to upload (max 10 MB). " +
                "Try taking a closer photo or enter the event manually."
            );
        }
        if (status === 403) {
            return "You don't have permission to scan documents in this workspace.";
        }
        if (status === 429) {
            return (
                "Scanning is busy or reached the rate limit. " +
                "Wait a moment and try again, or enter the event manually."
            );
        }
        if (status === 503) {
            return (
                "Document scanning is currently unavailable on this server. " +
                "Please enter the event manually."
            );
        }
        if (status === 502 || status === 504) {
            return (
                "Scanning timed out before finishing. " +
                "Try cropping closer to the text or enter the event manually."
            );
        }
        return (
            "We couldn't process this image right now. " +
            "Try again or enter the event manually."
        );
    }

    function clearFormOcrHints(form) {
        if (!form) return;
        form.querySelectorAll(".ocr-field-hint").forEach((el) => el.remove());
        form.querySelectorAll(".is-ocr-missing, .is-ocr-warning").forEach((el) => {
            el.classList.remove("is-ocr-missing", "is-ocr-warning");
        });
        form.querySelectorAll("[data-ocr-flagged='true']").forEach((input) => {
            delete input.dataset.ocrFlagged;
            if (input.dataset.ocrAriaInvalid === "true") {
                input.removeAttribute("aria-invalid");
                delete input.dataset.ocrAriaInvalid;
            }
        });
        const banner = form.querySelector("[data-ocr-form-banner]");
        if (banner) {
            banner.textContent = "";
            banner.hidden = true;
        }
    }

    function attachHintClearOnEdit(wrap, input) {
        if (!input || input.dataset.ocrClearBound === "true") return;
        input.dataset.ocrClearBound = "true";

        function clearThisField() {
            if (wrap) {
                wrap.classList.remove("is-ocr-missing", "is-ocr-warning");
                wrap.querySelectorAll(".ocr-field-hint").forEach((el) => el.remove());
            }
            if (input.dataset.ocrAriaInvalid === "true" && input.value.trim()) {
                input.removeAttribute("aria-invalid");
                delete input.dataset.ocrAriaInvalid;
            }
            delete input.dataset.ocrFlagged;
        }

        input.addEventListener("input", clearThisField);
        input.addEventListener("change", clearThisField);
    }

    function addFieldHint(form, fieldKey, message, kind) {
        const meta = FIELD_SELECTORS[fieldKey];
        if (!meta || !form || !message) return null;
        const input = form.querySelector(meta.input);
        const wrap =
            form.querySelector(meta.wrap) || (input ? input.closest(".field") : null);
        if (!wrap || !input) return null;

        wrap.querySelectorAll(".ocr-field-hint").forEach((el) => el.remove());
        wrap.classList.remove("is-ocr-missing", "is-ocr-warning");
        wrap.classList.add(kind === "missing" ? "is-ocr-missing" : "is-ocr-warning");

        const hint = document.createElement("small");
        hint.className =
            "ocr-field-hint " + (kind === "missing" ? "is-missing" : "is-warning");
        if (kind === "missing") {
            hint.setAttribute("data-ocr-missing", "true");
            if (!input.hasAttribute("aria-invalid")) {
                input.setAttribute("aria-invalid", "true");
                input.dataset.ocrAriaInvalid = "true";
            }
        }
        hint.textContent = message;
        wrap.appendChild(hint);

        input.dataset.ocrFlagged = "true";
        attachHintClearOnEdit(wrap, input);
        return input;
    }

    function initializeEventModeShell(shell) {
        if (!shell || shell.dataset.ocrReady === "true") return;
        shell.dataset.ocrReady = "true";

        const tabs = Array.from(shell.querySelectorAll("[data-event-tab]"));
        const panels = Array.from(shell.querySelectorAll("[data-event-tabpanel]"));
        const form = shell.querySelector("[data-event-form]");
        const ocrPanel = shell.querySelector("[data-ocr-panel]");

        function activateTab(mode, options) {
            const opts = options || {};
            let activeTabEl = null;
            tabs.forEach((tab) => {
                const selected = tab.dataset.eventTab === mode;
                tab.classList.toggle("is-active", selected);
                tab.setAttribute("aria-selected", selected ? "true" : "false");
                tab.setAttribute("tabindex", selected ? "0" : "-1");
                if (selected) activeTabEl = tab;
            });
            panels.forEach((panel) => {
                panel.hidden = panel.dataset.eventTabpanel !== mode;
            });
            if (opts.focusTab && activeTabEl) {
                activeTabEl.focus();
            }
        }

        tabs.forEach((tab, index) => {
            tab.addEventListener("click", () => {
                activateTab(tab.dataset.eventTab);
            });
            tab.addEventListener("keydown", (event) => {
                let targetIndex = null;
                if (event.key === "ArrowRight") {
                    targetIndex = (index + 1) % tabs.length;
                } else if (event.key === "ArrowLeft") {
                    targetIndex = (index - 1 + tabs.length) % tabs.length;
                } else if (event.key === "Home") {
                    targetIndex = 0;
                } else if (event.key === "End") {
                    targetIndex = tabs.length - 1;
                }
                if (targetIndex !== null) {
                    event.preventDefault();
                    activateTab(tabs[targetIndex].dataset.eventTab, { focusTab: true });
                }
            });
        });

        shell.querySelectorAll("[data-ocr-switch-manual]").forEach((btn) => {
            btn.addEventListener("click", () => {
                activateTab("manual");
                if (form) {
                    const titleInput = form.querySelector('[name="title"]');
                    if (titleInput) titleInput.focus();
                }
            });
        });

        if (!ocrPanel) return;

        const ocrUrl = ocrPanel.dataset.ocrUrl || "";
        const fileInput = ocrPanel.querySelector("[data-ocr-file-input]");
        const cameraInput = ocrPanel.querySelector("[data-ocr-camera-input]");
        const dropzone = ocrPanel.querySelector("[data-ocr-dropzone]");
        const browseBtn = ocrPanel.querySelector("[data-ocr-browse]");
        const cameraBtn = ocrPanel.querySelector("[data-ocr-camera]");
        const previewCard = ocrPanel.querySelector("[data-ocr-preview-card]");
        const previewImg = ocrPanel.querySelector("[data-ocr-preview-img]");
        const fileMeta = ocrPanel.querySelector("[data-ocr-file-meta]");
        const replaceBtn = ocrPanel.querySelector("[data-ocr-replace]");
        const removeBtn = ocrPanel.querySelector("[data-ocr-remove]");
        const extractBtn = ocrPanel.querySelector("[data-ocr-extract]");
        const loadingEl = ocrPanel.querySelector("[data-ocr-loading]");
        const loadingTitleEl = ocrPanel.querySelector("[data-ocr-loading-title]");
        const loadingSubEl = ocrPanel.querySelector("[data-ocr-loading-sub]");
        const errorEl = ocrPanel.querySelector("[data-ocr-error]");
        const errorMsgEl = ocrPanel.querySelector("[data-ocr-error-message]");
        const resultEl = ocrPanel.querySelector("[data-ocr-result]");
        const candidatesEl = ocrPanel.querySelector("[data-ocr-candidates]");
        const candidateListEl = ocrPanel.querySelector("[data-ocr-candidate-list]");
        const warningsEl = ocrPanel.querySelector("[data-ocr-draft-warnings]");
        const endDateRow = ocrPanel.querySelector('[data-ocr-row="end_date"]');
        const applyBtn = ocrPanel.querySelector("[data-ocr-apply]");

        let selectedFile = null;
        let activeObjectUrl = null;
        let activeController = null;
        let activePreparation = null;
        let selectionGeneration = 0;
        let lastScanResult = null;
        let selectedCandidateIndex = 0;

        function revokePreviewUrl() {
            if (activeObjectUrl) {
                URL.revokeObjectURL(activeObjectUrl);
                activeObjectUrl = null;
            }
        }

        function showError(message) {
            if (errorMsgEl) errorMsgEl.textContent = message;
            if (errorEl) errorEl.hidden = false;
        }

        function hideError() {
            if (errorEl) errorEl.hidden = true;
            if (errorMsgEl) errorMsgEl.textContent = "";
        }

        function setBusy(isBusy, copy) {
            if (loadingTitleEl) {
                loadingTitleEl.textContent =
                    (copy && copy.title) ||
                    "Reading your document and finding event details...";
            }
            if (loadingSubEl) {
                loadingSubEl.textContent =
                    (copy && copy.sub) || "Checking orientation and text clarity.";
            }
            if (loadingEl) loadingEl.hidden = !isBusy;
            if (extractBtn) extractBtn.disabled = isBusy;
            if (replaceBtn) replaceBtn.disabled = isBusy;
            if (removeBtn) removeBtn.disabled = isBusy;
            if (browseBtn) browseBtn.disabled = isBusy;
            if (cameraBtn) cameraBtn.disabled = isBusy;
        }

        function clearSelectedFile(keepError) {
            selectionGeneration += 1;
            activePreparation = null;
            if (activeController) {
                activeController.abort();
                activeController = null;
            }
            selectedFile = null;
            lastScanResult = null;
            selectedCandidateIndex = 0;
            revokePreviewUrl();
            if (previewImg) previewImg.removeAttribute("src");
            if (fileMeta) fileMeta.textContent = "";
            if (fileInput) fileInput.value = "";
            if (cameraInput) cameraInput.value = "";
            if (previewCard) previewCard.hidden = true;
            if (dropzone) dropzone.hidden = false;
            if (resultEl) resultEl.hidden = true;
            setBusy(false);
            if (!keepError) hideError();
        }

        function setSelectedFile(file) {
            hideError();
            if (resultEl) resultEl.hidden = true;
            lastScanResult = null;
            selectedCandidateIndex = 0;

            const clientError = validateRawFile(file);
            if (clientError) {
                clearSelectedFile(true);
                showError(clientError);
                return;
            }

            if (activeController) {
                activeController.abort();
                activeController = null;
            }

            selectionGeneration += 1;
            const myGen = selectionGeneration;
            selectedFile = null;
            setBusy(true, {
                title: "Preparing image for scanning...",
                sub: "Checking orientation and optimizing size for OCR.",
            });

            activePreparation = prepareImageForOcr(file)
                .then((prepared) => {
                    if (myGen !== selectionGeneration) return null;
                    selectedFile = prepared.uploadFile;
                    revokePreviewUrl();
                    activeObjectUrl = URL.createObjectURL(selectedFile);
                    if (previewImg) {
                        previewImg.src = activeObjectUrl;
                    }
                    if (fileMeta) {
                        const baseName = file.name || selectedFile.name || "Selected image";
                        if (
                            prepared.compressed &&
                            prepared.originalSize &&
                            prepared.finalSize !== prepared.originalSize
                        ) {
                            fileMeta.textContent =
                                baseName +
                                " (" +
                                formatFileSize(prepared.originalSize) +
                                " -> " +
                                formatFileSize(prepared.finalSize) +
                                ")";
                        } else {
                            fileMeta.textContent =
                                baseName + " (" + formatFileSize(selectedFile.size) + ")";
                        }
                    }
                    if (dropzone) dropzone.hidden = true;
                    if (previewCard) previewCard.hidden = false;
                    return selectedFile;
                })
                .catch((error) => {
                    if (myGen !== selectionGeneration) return null;
                    clearSelectedFile(true);
                    showError(
                        (error && error.message) ||
                            "We couldn't prepare this photo. Choose a different image or enter the event manually."
                    );
                    return null;
                })
                .finally(() => {
                    if (myGen === selectionGeneration) {
                        activePreparation = null;
                        if (!activeController) setBusy(false);
                    }
                });
        }

        if (previewImg) {
            previewImg.addEventListener("error", () => {
                if (activeObjectUrl) {
                    showError(
                        "We couldn't display a preview of this image. " +
                            "Try another photo or click Extract Event Details to test it."
                    );
                }
            });
        }

        if (browseBtn && fileInput) {
            browseBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                fileInput.click();
            });
        }
        if (replaceBtn && fileInput) {
            replaceBtn.addEventListener("click", () => {
                fileInput.click();
            });
        }
        if (cameraBtn && cameraInput) {
            cameraBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                cameraInput.click();
            });
        }
        if (removeBtn) {
            removeBtn.addEventListener("click", () => {
                clearSelectedFile(false);
                if (dropzone) dropzone.focus();
            });
        }

        if (fileInput) {
            fileInput.addEventListener("change", () => {
                const file = fileInput.files && fileInput.files[0];
                if (file) setSelectedFile(file);
            });
        }
        if (cameraInput) {
            cameraInput.addEventListener("change", () => {
                const file = cameraInput.files && cameraInput.files[0];
                if (file) setSelectedFile(file);
            });
        }

        function bindDragTarget(target) {
            if (!target) return;
            ["dragenter", "dragover"].forEach((evtName) => {
                target.addEventListener(evtName, (event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    target.classList.add("is-dragover");
                });
            });
            ["dragleave", "drop"].forEach((evtName) => {
                target.addEventListener(evtName, (event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    target.classList.remove("is-dragover");
                });
            });
            target.addEventListener("drop", (event) => {
                const files = event.dataTransfer && event.dataTransfer.files;
                if (files && files[0]) {
                    setSelectedFile(files[0]);
                }
            });
        }

        bindDragTarget(dropzone);
        bindDragTarget(previewCard);

        if (dropzone && fileInput) {
            dropzone.addEventListener("click", (event) => {
                if (!event.target.closest("button")) {
                    fileInput.click();
                }
            });
            dropzone.addEventListener("keydown", (event) => {
                if (
                    (event.key === "Enter" || event.key === " ") &&
                    event.target === dropzone
                ) {
                    event.preventDefault();
                    fileInput.click();
                }
            });
        }

        function setPreviewValue(fieldKey, value) {
            const el = ocrPanel.querySelector('[data-ocr-val="' + fieldKey + '"]');
            if (!el) return;
            const hasValue = Boolean(value && String(value).trim());
            el.textContent = hasValue ? String(value).trim() : "Not found";
            el.classList.toggle("is-missing-val", !hasValue);
        }

        function setPreviewRow(fieldKey, shown) {
            const row = ocrPanel.querySelector('[data-ocr-row="' + fieldKey + '"]');
            if (row) row.hidden = !shown;
        }

        function renderCandidate(candidate) {
            if (!candidate || !candidate.event) return;
            const ev = candidate.event;
            const disp = candidate.display || {};

            setPreviewValue("title", disp.title || ev.title);
            setPreviewValue("date", disp.date || ev.date);
            setPreviewValue("start_time", disp.start_time || ev.start_time);
            setPreviewValue("end_date", disp.end_date || ev.end_date);
            setPreviewValue("end_time", disp.end_time || ev.end_time);
            setPreviewValue("location", disp.location || ev.location);
            // Show a meeting only when one was found, and then no "Location: Not found".
            ["meeting_platform", "meeting_url"].forEach((fieldKey) => {
                setPreviewValue(fieldKey, ev[fieldKey]);
                setPreviewRow(fieldKey, Boolean(ev[fieldKey]));
            });
            setPreviewRow("location", Boolean(ev.location) || !ev.location_type);

            if (endDateRow) {
                endDateRow.hidden = !(
                    ev.end_date && String(ev.end_date).trim() !== String(ev.date || "")
                );
            }

            if (warningsEl) {
                warningsEl.textContent = "";
                const notes = [];
                const seen = new Set();

                (candidate.warnings || []).forEach((w) => {
                    if (w && w.message && !seen.has(w.message)) {
                        seen.add(w.message);
                        notes.push(w.message);
                    }
                });
                (candidate.missing_fields || []).forEach((f) => {
                    const msg =
                        candidate.missing_field_messages &&
                        candidate.missing_field_messages[f];
                    if (msg && !seen.has(msg)) {
                        seen.add(msg);
                        notes.push(msg);
                    }
                });

                if (notes.length > 0) {
                    const box = document.createElement("div");
                    box.className = "ocr-warning-box";
                    const list = document.createElement("ul");
                    list.className = "ocr-warning-list";
                    notes.forEach((msg) => {
                        const li = document.createElement("li");
                        li.textContent = msg;
                        list.appendChild(li);
                    });
                    box.appendChild(list);
                    warningsEl.appendChild(box);
                    warningsEl.hidden = false;
                } else {
                    warningsEl.hidden = true;
                }
            }
        }

        function renderScanResult(data) {
            lastScanResult = data;
            selectedCandidateIndex = 0;

            const candidates =
                Array.isArray(data.candidates) && data.candidates.length > 0
                    ? data.candidates
                    : [data];

            if (candidatesEl && candidateListEl) {
                candidateListEl.textContent = "";
                if (data.multiple_events && candidates.length > 1) {
                    candidates.forEach((cand, idx) => {
                        const btn = document.createElement("button");
                        btn.type = "button";
                        btn.className =
                            "ocr-candidate-chip" + (idx === 0 ? " is-active" : "");
                        btn.setAttribute("aria-pressed", idx === 0 ? "true" : "false");

                        const disp = cand.display || {};
                        const ev = cand.event || {};
                        const parts = [
                            "Event " + (idx + 1),
                            disp.title || ev.title || "Untitled",
                        ];
                        if (disp.date || ev.date) parts.push(disp.date || ev.date);
                        if (disp.start_time || ev.start_time) {
                            parts.push(disp.start_time || ev.start_time);
                        }
                        btn.textContent = parts.join(" — ");

                        btn.addEventListener("click", () => {
                            selectedCandidateIndex = idx;
                            candidateListEl
                                .querySelectorAll(".ocr-candidate-chip")
                                .forEach((chip, chipIdx) => {
                                    const active = chipIdx === idx;
                                    chip.classList.toggle("is-active", active);
                                    chip.setAttribute(
                                        "aria-pressed",
                                        active ? "true" : "false"
                                    );
                                });
                            renderCandidate(candidates[idx]);
                        });
                        candidateListEl.appendChild(btn);
                    });
                    candidatesEl.hidden = false;
                } else {
                    candidatesEl.hidden = true;
                }
            }

            renderCandidate(candidates[0]);
            if (resultEl) {
                resultEl.hidden = false;
                resultEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
            }
        }

        if (extractBtn) {
            extractBtn.addEventListener("click", async () => {
                if (activePreparation) {
                    await activePreparation;
                }
                if (!selectedFile) {
                    showError("Choose an image to scan before extracting details.");
                    return;
                }
                if (selectedFile.size > MAX_UPLOAD_BYTES) {
                    showError(
                        "This image is still too large to upload (max 8 MB). " +
                            "Try cropping closer or enter the event manually."
                    );
                    return;
                }
                if (!ocrUrl) {
                    showError(
                        "Scanning is unavailable right now. " +
                            "Please enter your event manually."
                    );
                    return;
                }

                if (activeController) activeController.abort();
                const controller = new AbortController();
                activeController = controller;

                hideError();
                if (resultEl) resultEl.hidden = true;
                setBusy(true);

                const formData = new FormData();
                formData.append(
                    "document",
                    selectedFile,
                    selectedFile.name || "scan.jpg"
                );
                const tzInput = form ? form.querySelector('input[name="timezone"]') : null;
                if (tzInput && tzInput.value) {
                    formData.append("timezone", tzInput.value);
                }

                const csrfInput = form
                    ? form.querySelector('input[name="csrfmiddlewaretoken"]')
                    : null;
                const csrfToken =
                    (csrfInput && csrfInput.value) || readCookie("csrftoken");

                fetch(ocrUrl, {
                    method: "POST",
                    body: formData,
                    credentials: "same-origin",
                    signal: controller.signal,
                    headers: {
                        "X-CSRFToken": csrfToken,
                        "X-Requested-With": "XMLHttpRequest",
                    },
                })
                    .then((response) => {
                        if (controller.signal.aborted) return null;
                        if (
                            response.status === 401 ||
                            (response.redirected &&
                                new URL(response.url, window.location.href).pathname ===
                                    "/accounts/login/")
                        ) {
                            throw new Error(
                                "Your session expired. Reload the page and sign in to scan documents."
                            );
                        }
                        return response.text().then((bodyText) => {
                            let data = null;
                            try {
                                data = bodyText ? JSON.parse(bodyText) : null;
                            } catch (e) {
                                data = null;
                            }
                            if (!response.ok || (data && data.status === "error")) {
                                throw new Error(classifyHttpFailure(response.status, data));
                            }
                            if (!data) {
                                throw new Error(classifyHttpFailure(response.status, null));
                            }
                            return data;
                        });
                    })
                    .then((data) => {
                        if (data && !controller.signal.aborted) {
                            renderScanResult(data);
                        }
                    })
                    .catch((error) => {
                        if (error && error.name === "AbortError") return;
                        showError(
                            (error && error.message) ||
                                "We couldn't reach the server to read this image. " +
                                    "Check your connection or enter the event manually."
                        );
                    })
                    .finally(() => {
                        if (activeController === controller) {
                            activeController = null;
                            setBusy(false);
                        }
                    });
            });
        }

        if (applyBtn) {
            applyBtn.addEventListener("click", () => {
                if (!lastScanResult || !form) return;
                const candidates =
                    Array.isArray(lastScanResult.candidates) &&
                    lastScanResult.candidates.length > 0
                        ? lastScanResult.candidates
                        : [lastScanResult];
                const candidate = candidates[selectedCandidateIndex] || candidates[0];
                if (!candidate || !candidate.event) return;

                const ev = candidate.event;
                clearFormOcrHints(form);
                // The scan replaces an AI suggestion, so its notes no longer apply.
                form.querySelectorAll("[data-ai-result]").forEach((el) => el.remove());

                const titleInput = form.querySelector('[name="title"]');
                const dateInput = form.querySelector('[name="date"]');
                const startTimeInput = form.querySelector('[name="start_time"]');
                const endTimeInput = form.querySelector('[name="end_time"]');
                const endDateInput = form.querySelector('[name="end_date"]');
                const toggleEndDate = form.querySelector("[data-toggle-end-date]");
                const locationInput = form.querySelector('[name="location"]');
                const latInput = form.querySelector('[name="latitude"]');
                const lonInput = form.querySelector('[name="longitude"]');
                const timesContainer = form.querySelector("[data-progressive-times]");

                form.dataset.ocrSuppressSuggest = "true";
                try {
                    if (titleInput) titleInput.value = ev.title || "";
                    if (dateInput) {
                        dateInput.value = ev.date || "";
                        dateInput.dispatchEvent(new Event("input", { bubbles: true }));
                        dateInput.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                    if (startTimeInput) {
                        startTimeInput.value = ev.start_time || "";
                        startTimeInput.dispatchEvent(
                            new Event("change", { bubbles: true })
                        );
                    }
                    if (endTimeInput) {
                        delete endTimeInput.dataset.autoSuggested;
                        endTimeInput.value = ev.end_time || "";
                        endTimeInput.dispatchEvent(
                            new Event("change", { bubbles: true })
                        );
                    }
                    const hasSeparateEndDate = Boolean(
                        ev.end_date && ev.end_date !== ev.date
                    );
                    if (toggleEndDate) {
                        toggleEndDate.checked = hasSeparateEndDate;
                        toggleEndDate.dispatchEvent(
                            new Event("change", { bubbles: true })
                        );
                    }
                    if (endDateInput) {
                        endDateInput.value = hasSeparateEndDate ? ev.end_date : "";
                        if (hasSeparateEndDate) {
                            endDateInput.dispatchEvent(
                                new Event("change", { bubbles: true })
                            );
                        }
                    }
                    ["meeting_platform", "meeting_url"].forEach((fieldKey) => {
                        const input = form.querySelector('[name="' + fieldKey + '"]');
                        if (input) input.value = ev[fieldKey] || "";
                    });
                    if (latInput) latInput.value = "";
                    if (lonInput) lonInput.value = "";
                    if (locationInput) {
                        locationInput.value = ev.location || "";
                        // Trigger progressive details without opening Photon search menu.
                        locationInput.dispatchEvent(
                            new Event("change", { bubbles: true })
                        );
                    }
                    const typeRadio = form.querySelector(
                        '[name="location_type"][value="' +
                            (ev.location_type || "in_person") +
                            '"]'
                    );
                    if (typeRadio) {
                        typeRadio.checked = true;
                        typeRadio.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                } finally {
                    delete form.dataset.ocrSuppressSuggest;
                }

                const flaggedInputs = [];
                const missingFields = candidate.missing_fields || [];
                const missingMsgs = candidate.missing_field_messages || {};
                missingFields.forEach((fieldKey) => {
                    const meta = FIELD_SELECTORS[fieldKey];
                    const msg =
                        missingMsgs[fieldKey] ||
                        "Couldn't identify the " +
                            ((meta && meta.label) || fieldKey) +
                            ". Please enter it manually.";
                    const inputEl = addFieldHint(form, fieldKey, msg, "missing");
                    if (inputEl) flaggedInputs.push(inputEl);
                });

                const fieldWarnings = candidate.field_warnings || {};
                Object.keys(fieldWarnings).forEach((fieldKey) => {
                    if (missingFields.indexOf(fieldKey) !== -1) return;
                    const rawMsg = fieldWarnings[fieldKey];
                    const msg = Array.isArray(rawMsg)
                        ? rawMsg.join(" ").trim()
                        : rawMsg;
                    if (msg) {
                        const inputEl = addFieldHint(form, fieldKey, msg, "warning");
                        if (inputEl && flaggedInputs.length === 0) {
                            flaggedInputs.push(inputEl);
                        }
                    }
                });

                if (timesContainer) {
                    if (
                        timesContainer.querySelector("[data-ocr-missing]") ||
                        (startTimeInput && startTimeInput.value.trim()) ||
                        (endTimeInput && endTimeInput.value.trim())
                    ) {
                        timesContainer.hidden = false;
                    }
                }

                const banner = form.querySelector("[data-ocr-form-banner]");
                if (banner) {
                    banner.textContent = "";
                    const strong = document.createElement("strong");
                    strong.textContent = "Scanned details added. ";
                    const copy = document.createElement("span");
                    if (missingFields.length > 0) {
                        copy.textContent =
                            "Please enter the missing highlighted fields, pick who’s going, " +
                            "and click Check details before saving.";
                    } else if (Object.keys(fieldWarnings).length > 0) {
                        copy.textContent =
                            "Please double-check any highlighted dates or times, pick who’s going, " +
                            "and review before saving.";
                    } else {
                        copy.textContent =
                            "Review and edit anything below, pick who’s going, and continue.";
                    }
                    banner.appendChild(strong);
                    banner.appendChild(copy);
                    banner.hidden = false;
                }

                activateTab("manual");
                const focusTarget = flaggedInputs[0] || titleInput;
                if (focusTarget) {
                    focusTarget.scrollIntoView({ behavior: "smooth", block: "center" });
                    focusTarget.focus({ preventScroll: true });
                }
            });
        }
    }

    const exported = {
        MAX_RAW_INPUT_BYTES,
        MAX_UPLOAD_BYTES,
        SKIP_COMPRESS_BYTES,
        OCR_TARGET_MAX_SIDE,
        MAX_UPLOAD_PIXELS,
        isHeicFile,
        validateRawFile,
        computeTargetDimensions,
        shouldKeepOriginal,
        buildOutputFileName,
        classifyHttpFailure,
        prepareImageForOcr,
    };
    if (typeof module !== "undefined" && module.exports) {
        module.exports = exported;
    }
    if (root) {
        root.SyncmilyOcrHelpers = exported;
    }

    function initializeAllModeShells() {
        if (typeof document === "undefined") return;
        document.querySelectorAll("[data-event-mode-shell]").forEach((shell) => {
            initializeEventModeShell(shell);
        });
    }

    if (typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", initializeAllModeShells);
        } else {
            initializeAllModeShells();
        }

        if (typeof MutationObserver === "function") {
            const observer = new MutationObserver(() => {
                initializeAllModeShells();
            });
            observer.observe(document.documentElement, {
                childList: true,
                subtree: true,
            });
        }
    }
})(typeof window !== "undefined" ? window : globalThis);
