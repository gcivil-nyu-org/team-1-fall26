"use strict";

(function () {
    function initializeProgressiveEventForm(form) {
        if (!form || form.dataset.progressiveInitialized === "true") {
            return;
        }

        form.dataset.progressiveInitialized = "true";
        form.dataset.progressiveReady = "true";

        const titleInput = form.querySelector('input[name="title"]');
        const dateInput = form.querySelector('input[name="date"]');
        const startTimeInput = form.querySelector('input[name="start_time"]');
        const endTimeInput = form.querySelector('input[name="end_time"]');
        const endDateInput = form.querySelector('input[name="end_date"]');
        const toggleEndDate = form.querySelector("[data-toggle-end-date]");
        const timesContainer = form.querySelector("[data-progressive-times]");
        const endDateField = form.querySelector("[data-end-date-field]");

        const locationInput = form.querySelector('input[name="location"]');
        const latitudeInput = form.querySelector('input[name="latitude"]');
        const longitudeInput = form.querySelector('input[name="longitude"]');
        const locationDetails = form.querySelector(
            "[data-progressive-location-details]"
        );
        const transportSelect = form.querySelector(
            'select[name="transport_mode"]'
        );
        const rideCheckbox = form.querySelector(
            'input[name="requires_transport"]'
        );
        const driversContainer = form.querySelector(
            "[data-progressive-drivers]"
        );
        const dropoffSelect = form.querySelector(
            'select[name="dropoff_driver"]'
        );
        const pickupSelect = form.querySelector(
            'select[name="pickup_driver"]'
        );
        const timezoneInput = form.querySelector('input[name="timezone"]');
        const tentativeCheckbox = form.querySelector('input[name="is_tentative"]');
        const reviewPanel = form.querySelector("[data-event-review]");
        const reviewNotice = form.querySelector("[data-review-notice]");

        const whoPick = form.querySelector(".who-pick");
        const whoToggle = form.querySelector("[data-who-toggle]");
        const whoDrawer = form.querySelector("[data-who-drawer]");
        const whoEmpty = form.querySelector("[data-who-empty]");
        const whoSelectedAvatars = form.querySelector(
            "[data-who-selected-avatars]"
        );
        const whoToggleText = form.querySelector(".who-toggle-text");

        // Step 2: Date and Time Progressive Logic
        function updateTimesVisibility() {
            if (!timesContainer) return;
            const hasDate = Boolean(dateInput && dateInput.value.trim());
            const hasTimeValues = Boolean(
                (startTimeInput && startTimeInput.value.trim()) ||
                (endTimeInput && endTimeInput.value.trim())
            );
            const hasTimeErrors = Boolean(
                form.querySelector(
                    ".field-start_time .errorlist, .field-end_time .errorlist, " +
                    "[data-progressive-times] [data-ocr-missing]"
                ) ||
                (startTimeInput &&
                    startTimeInput.getAttribute("aria-invalid") === "true") ||
                (endTimeInput &&
                    endTimeInput.getAttribute("aria-invalid") === "true")
            );

            if (hasDate || hasTimeValues || hasTimeErrors) {
                timesContainer.hidden = false;
            } else {
                timesContainer.hidden = true;
            }
        }

        function autoSuggestEndTime() {
            if (form.dataset.ocrSuppressSuggest === "true") return;
            if (!startTimeInput || !endTimeInput) return;
            const startVal = startTimeInput.value.trim();
            if (!startVal) return;

            const parts = startVal.split(":");
            if (parts.length < 2) return;
            const h = parseInt(parts[0], 10);
            const m = parseInt(parts[1], 10);
            if (isNaN(h) || isNaN(m)) return;

            const nextH = (h + 1) % 24;
            const suggested =
                String(nextH).padStart(2, "0") + ":" + String(m).padStart(2, "0");

            if (
                !endTimeInput.value ||
                endTimeInput.dataset.autoSuggested === "true"
            ) {
                endTimeInput.value = suggested;
                endTimeInput.dataset.autoSuggested = "true";
                endTimeInput.dispatchEvent(new Event("input", { bubbles: true }));
            }
        }

        if (dateInput) {
            dateInput.addEventListener("input", updateTimesVisibility);
            dateInput.addEventListener("change", updateTimesVisibility);
        }

        if (startTimeInput) {
            startTimeInput.addEventListener("change", updateTimesVisibility);
            startTimeInput.addEventListener("input", updateTimesVisibility);
            startTimeInput.addEventListener("change", autoSuggestEndTime);
            startTimeInput.addEventListener("input", () => {
                if (startTimeInput.value.length === 5) {
                    autoSuggestEndTime();
                }
            });
        }

        if (endTimeInput) {
            endTimeInput.addEventListener("change", updateTimesVisibility);
            endTimeInput.addEventListener("input", () => {
                delete endTimeInput.dataset.autoSuggested;
                updateTimesVisibility();
            });
        }

        function updateEndDateVisibility() {
            if (!toggleEndDate || !endDateField) return;
            if (toggleEndDate.checked) {
                endDateField.hidden = false;
                // Re-ticking brings back the day that unticking cleared (#219).
                if (
                    endDateInput &&
                    !endDateInput.value &&
                    endDateInput.dataset.clearedValue
                ) {
                    endDateInput.value = endDateInput.dataset.clearedValue;
                }
            } else {
                endDateField.hidden = true;
                if (endDateInput) {
                    if (endDateInput.value) {
                        endDateInput.dataset.clearedValue = endDateInput.value;
                    }
                    endDateInput.value = "";
                }
            }
        }

        if (toggleEndDate) {
            toggleEndDate.addEventListener("change", updateEndDateVisibility);
        }

        // Step 4: Location & Transportation Mode Progressive Logic
        function updateLocationDetailsVisibility() {
            if (!locationDetails) return;
            const locVal = locationInput ? locationInput.value.trim() : "";
            const hasLocation = locVal.length > 0;
            const hasLocErrors = Boolean(
                form.querySelector(
                    ".field-transport .errorlist, .field-ride-toggle .errorlist, " +
                    ".field-dropoff_driver .errorlist, .field-pickup_driver .errorlist"
                )
            );

            if (hasLocation || hasLocErrors) {
                locationDetails.hidden = false;
            } else {
                locationDetails.hidden = true;
                if (latitudeInput) latitudeInput.value = "";
                if (longitudeInput) longitudeInput.value = "";
                if (rideCheckbox && rideCheckbox.checked) {
                    rideCheckbox.checked = false;
                    updateDriversVisibility();
                }
            }
        }

        if (locationInput) {
            locationInput.addEventListener("input", updateLocationDetailsVisibility);
            locationInput.addEventListener("change", updateLocationDetailsVisibility);
        }

        // Step 5: Ride & Driver Assignment Progressive Logic
        function updateDriversVisibility() {
            if (!driversContainer) return;
            const isRideChecked = Boolean(rideCheckbox && rideCheckbox.checked);
            const hasDriverErrors = Boolean(
                form.querySelector(
                    ".field-dropoff_driver .errorlist, .field-pickup_driver .errorlist"
                )
            );

            if (isRideChecked || hasDriverErrors) {
                driversContainer.hidden = false;
            } else {
                driversContainer.hidden = true;
                if (dropoffSelect) dropoffSelect.value = "";
                if (pickupSelect) pickupSelect.value = "";
            }
        }

        if (rideCheckbox) {
            rideCheckbox.addEventListener("change", () => {
                // A ride needs a driver, so it goes by car. The choice stays editable.
                if (rideCheckbox.checked && transportSelect) {
                    transportSelect.value = "driving";
                }
                updateDriversVisibility();
            });
        }

        // Step 3: Compact Family Members Selection Logic
        function updateWhoSummary() {
            if (!whoPick) return;
            const checkedBoxes = whoPick.querySelectorAll(
                'input[name="participants"]:checked'
            );

            if (checkedBoxes.length === 0) {
                if (whoEmpty) whoEmpty.hidden = false;
                if (whoSelectedAvatars) whoSelectedAvatars.replaceChildren();
                if (whoToggleText) whoToggleText.textContent = "Choose members";
            } else {
                if (whoEmpty) whoEmpty.hidden = true;
                if (whoToggleText) {
                    whoToggleText.textContent =
                        "Edit (" + checkedBoxes.length + " selected)";
                }
                if (whoSelectedAvatars) {
                    whoSelectedAvatars.replaceChildren();
                    checkedBoxes.forEach((checkbox) => {
                        const label = checkbox.closest("label");
                        if (!label) return;
                        const nameSpan = label.querySelector('[translate="no"]');
                        const name = nameSpan ? nameSpan.textContent.trim() : "";
                        const hue = label.dataset.hue || "";
                        const customColor = label.style.getPropertyValue("--hue") || "";

                        const chip = document.createElement("span");
                        chip.className = "pill who-avatar-chip";
                        chip.setAttribute("translate", "no");
                        if (hue) chip.dataset.hue = hue;
                        if (customColor) chip.style.setProperty("--hue", customColor);
                        chip.textContent = name;
                        whoSelectedAvatars.appendChild(chip);
                    });
                }
            }
        }

        if (whoToggle && whoDrawer) {
            whoToggle.addEventListener("click", (e) => {
                e.preventDefault();
                const willOpen = whoDrawer.hidden;
                whoDrawer.hidden = !willOpen;
                whoToggle.setAttribute("aria-expanded", String(willOpen));
            });
        }

        if (whoPick) {
            whoPick.addEventListener("change", (e) => {
                if (
                    e.target &&
                    e.target.matches('input[name="participants"]')
                ) {
                    updateWhoSummary();
                }
            });
        }

        // Submission Safeguards
        form.addEventListener("submit", () => {
            // If ride is disabled, ensure stale drivers are not sent
            if (!rideCheckbox || !rideCheckbox.checked) {
                if (dropoffSelect) dropoffSelect.value = "";
                if (pickupSelect) pickupSelect.value = "";
            }
            // If location is blank, clear stale coordinates
            if (locationInput && !locationInput.value.trim()) {
                if (latitudeInput) latitudeInput.value = "";
                if (longitudeInput) longitudeInput.value = "";
            }
            // If date is set but times are missing, ensure times are visible
            if (dateInput && dateInput.value.trim() && timesContainer) {
                timesContainer.hidden = false;
            }
        });

        const WEEKDAYS = [
            "Sunday",
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
        ];
        const SHORT_WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
        const MONTHS = [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ];
        const SHORT_MONTHS = [
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        ];

        function parseIsoDate(value) {
            const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec((value || "").trim());
            if (!match) return null;
            const year = parseInt(match[1], 10);
            const month = parseInt(match[2], 10);
            const day = parseInt(match[3], 10);
            const dt = new Date(Date.UTC(year, month - 1, day));
            if (
                dt.getUTCFullYear() !== year ||
                dt.getUTCMonth() !== month - 1 ||
                dt.getUTCDate() !== day
            ) {
                return null;
            }
            return dt;
        }

        function addDaysIso(isoDate, days) {
            const dt = parseIsoDate(isoDate);
            if (!dt) return "";
            const next = new Date(dt.getTime() + days * 86400000);
            const y = String(next.getUTCFullYear()).padStart(4, "0");
            const m = String(next.getUTCMonth() + 1).padStart(2, "0");
            const d = String(next.getUTCDate()).padStart(2, "0");
            return `${y}-${m}-${d}`;
        }

        function formatLongDate(dt) {
            return (
                `${WEEKDAYS[dt.getUTCDay()]} ` +
                `${dt.getUTCDate()} ${MONTHS[dt.getUTCMonth()]}`
            );
        }

        function formatShortDate(dt) {
            return (
                `${SHORT_WEEKDAYS[dt.getUTCDay()]} ` +
                `${dt.getUTCDate()} ${SHORT_MONTHS[dt.getUTCMonth()]}`
            );
        }

        function parseHhMm(value) {
            const match = /^(\d{1,2}):(\d{2})/.exec((value || "").trim());
            if (!match) return null;
            const hour = parseInt(match[1], 10);
            const minute = parseInt(match[2], 10);
            if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null;
            return {
                hour,
                minute,
                hhmm: `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`,
            };
        }

        function formatClockText(parsed) {
            const use24 = document.documentElement.dataset.clock === "24";
            const mm = String(parsed.minute).padStart(2, "0");
            if (use24) {
                return `${String(parsed.hour).padStart(2, "0")}:${mm}`;
            }
            const suffix = parsed.hour < 12 ? "AM" : "PM";
            return `${parsed.hour % 12 || 12}:${mm} ${suffix}`;
        }

        function makeTimeElement(parsed) {
            const el = document.createElement("time");
            el.setAttribute("data-clock", parsed.hhmm);
            el.textContent = formatClockText(parsed);
            return el;
        }

        function selectedOptionText(select) {
            if (!select || !select.options) return "";
            const opts = Array.prototype.slice.call(select.options);
            const byVal = opts.find((opt) => opt.value === select.value);
            if (byVal) return (byVal.text || byVal.textContent || "").trim();
            const byIndex =
                select.selectedIndex >= 0 ? opts[select.selectedIndex] : null;
            return byIndex
                ? (byIndex.text || byIndex.textContent || "").trim()
                : "";
        }

        function participantNamesById() {
            const names = new Map();
            if (!whoPick) return names;
            whoPick
                .querySelectorAll('input[name="participants"]')
                .forEach((checkbox) => {
                    const label = checkbox.closest("label");
                    const span = label
                        ? label.querySelector('[translate="no"]')
                        : null;
                    if (span) {
                        names.set(checkbox.value, span.textContent.trim());
                    }
                });
            return names;
        }

        function selectedParticipantNames() {
            if (!whoPick) return [];
            const names = [];
            whoPick
                .querySelectorAll('input[name="participants"]:checked')
                .forEach((checkbox) => {
                    const label = checkbox.closest("label");
                    const span = label
                        ? label.querySelector('[translate="no"]')
                        : null;
                    if (span) names.push(span.textContent.trim());
                });
            return names;
        }

        function driverDisplayName(select, memberNames) {
            if (!select || !select.value) return "Not assigned";
            if (memberNames.has(select.value)) {
                return memberNames.get(select.value);
            }
            return selectedOptionText(select) || "Not assigned";
        }

        function travelSnapshot() {
            const participantIds = whoPick
                ? Array.prototype.map.call(
                      whoPick.querySelectorAll('input[name="participants"]:checked'),
                      (cb) => cb.value
                  )
                : [];
            return JSON.stringify({
                date: dateInput ? dateInput.value.trim() : "",
                start: startTimeInput ? startTimeInput.value.trim() : "",
                end: endTimeInput ? endTimeInput.value.trim() : "",
                endDate:
                    endDateInput && (!toggleEndDate || toggleEndDate.checked)
                        ? endDateInput.value.trim()
                        : "",
                tz: timezoneInput ? timezoneInput.value.trim() : "",
                loc: locationInput ? locationInput.value.trim() : "",
                mode: transportSelect ? transportSelect.value : "",
                participants: participantIds,
            });
        }

        function formSnapshot() {
            return JSON.stringify({
                travel: travelSnapshot(),
                title: titleInput ? titleInput.value.trim() : "",
                ride: Boolean(rideCheckbox && rideCheckbox.checked),
                dropoff: dropoffSelect ? dropoffSelect.value : "",
                pickup: pickupSelect ? pickupSelect.value : "",
                tentative: Boolean(tentativeCheckbox && tentativeCheckbox.checked),
            });
        }

        const initialPromptEl = reviewPanel
            ? reviewPanel.querySelector("[data-review-prompt]")
            : null;
        const initialPromptText = initialPromptEl
            ? initialPromptEl.textContent
            : "";
        const initialFormSnapshot = reviewPanel ? formSnapshot() : "";
        const initialTravelSnapshot = reviewPanel ? travelSnapshot() : "";

        function syncReviewPanel(notify) {
            if (!reviewPanel) return;

            const titleEl = reviewPanel.querySelector("[data-review-title]");
            const whenEl = reviewPanel.querySelector("[data-review-when]");
            const participantsEl = reviewPanel.querySelector(
                "[data-review-participants]"
            );
            const whereEl = reviewPanel.querySelector("[data-review-where]");
            const driversEl = reviewPanel.querySelector("[data-review-drivers]");
            const statusEl = reviewPanel.querySelector(
                "[data-review-status-label]"
            );
            const promptEl = reviewPanel.querySelector("[data-review-prompt]");
            const travelStaleEl = reviewPanel.querySelector(
                "[data-review-travel-stale]"
            );
            const travelListEl = reviewPanel.querySelector(
                "[data-review-travel-list]"
            );

            const dirty = formSnapshot() !== initialFormSnapshot;
            const travelDirty = travelSnapshot() !== initialTravelSnapshot;

            if (titleEl) {
                titleEl.textContent =
                    (titleInput && titleInput.value.trim()) || "Untitled event";
            }

            if (whenEl) {
                const dateVal = dateInput ? dateInput.value.trim() : "";
                const startParsed = parseHhMm(
                    startTimeInput ? startTimeInput.value : ""
                );
                const endParsed = parseHhMm(
                    endTimeInput ? endTimeInput.value : ""
                );
                const startDateObj = parseIsoDate(dateVal);
                const tzName =
                    (timezoneInput && timezoneInput.value.trim()) ||
                    reviewPanel.dataset.timezone ||
                    "";
                const rawEndDate =
                    endDateInput && (!toggleEndDate || toggleEndDate.checked)
                        ? endDateInput.value.trim()
                        : "";

                if (startDateObj && startParsed && endParsed) {
                    const effectiveEndIso =
                        rawEndDate ||
                        (endParsed.hhmm < startParsed.hhmm
                            ? addDaysIso(dateVal, 1)
                            : dateVal);
                    const endDateObj = parseIsoDate(effectiveEndIso);
                    const parts = [
                        `${formatLongDate(startDateObj)}, `,
                        makeTimeElement(startParsed),
                        " to ",
                    ];
                    if (endDateObj && effectiveEndIso !== dateVal) {
                        parts.push(`${formatShortDate(endDateObj)}, `);
                    }
                    parts.push(makeTimeElement(endParsed));
                    if (tzName) parts.push(` (${tzName})`);
                    whenEl.replaceChildren.apply(whenEl, parts);
                    if (window.syncmilyClocks) window.syncmilyClocks(whenEl);
                } else {
                    const datePart = startDateObj
                        ? formatLongDate(startDateObj)
                        : "Date not set";
                    const startPart = startParsed
                        ? formatClockText(startParsed)
                        : "start time not set";
                    const endPart = endParsed
                        ? formatClockText(endParsed)
                        : "end time not set";
                    const tzPart = tzName ? ` (${tzName})` : "";
                    whenEl.textContent =
                        `${datePart}, ${startPart} to ${endPart}${tzPart}`;
                }
            }

            if (participantsEl) {
                const names = selectedParticipantNames();
                participantsEl.textContent =
                    names.length > 0 ? names.join(", ") : "All members";
            }

            if (whereEl) {
                const locVal = locationInput ? locationInput.value.trim() : "";
                if (locVal) {
                    const modeText = selectedOptionText(transportSelect).toLowerCase();
                    whereEl.textContent = modeText
                        ? `${locVal}, ${modeText}`
                        : locVal;
                } else {
                    whereEl.textContent = "No place set";
                }
            }

            if (driversEl) {
                if (rideCheckbox && rideCheckbox.checked) {
                    const memberNames = participantNamesById();
                    const dropoffName = driverDisplayName(
                        dropoffSelect,
                        memberNames
                    );
                    const pickupName = driverDisplayName(
                        pickupSelect,
                        memberNames
                    );
                    driversEl.textContent =
                        `Drop-off: ${dropoffName} · Pickup: ${pickupName}`;
                } else {
                    driversEl.textContent = "No transportation requested";
                }
            }

            if (statusEl) {
                statusEl.textContent =
                    tentativeCheckbox && tentativeCheckbox.checked
                        ? "Not confirmed yet"
                        : "Confirmed";
            }

            if (travelStaleEl) travelStaleEl.hidden = !travelDirty;
            if (travelListEl) travelListEl.hidden = travelDirty;

            if (promptEl) {
                if (dirty) {
                    const isEdit = reviewPanel.dataset.isEdit === "true";
                    promptEl.textContent = isEdit
                        ? "Updated to match your edits. Save your changes, or click Check details to re-verify."
                        : "Updated to match your edits. Add it, or click Check details to re-verify.";
                } else {
                    promptEl.textContent = initialPromptText;
                }
            }

            if (notify && dirty && reviewNotice) {
                reviewNotice.textContent = "Review updated to match your edits.";
            }
        }

        if (reviewPanel) {
            const onFieldChange = () => syncReviewPanel(true);
            form.addEventListener("input", onFieldChange);
            form.addEventListener("change", onFieldChange);
            window.addEventListener("pageshow", () => {
                if (form.isConnected !== false) syncReviewPanel(false);
            });
            document.addEventListener("syncmily:clock", () => {
                if (form.isConnected !== false) syncReviewPanel(false);
            });
        }

        // Initialize state on load
        updateTimesVisibility();
        updateEndDateVisibility();
        updateLocationDetailsVisibility();
        updateDriversVisibility();
        updateWhoSummary();
        syncReviewPanel(false);
    }

    function initializeAllForms() {
        document.querySelectorAll("[data-event-form]").forEach((form) => {
            initializeProgressiveEventForm(form);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initializeAllForms);
    } else {
        initializeAllForms();
    }

    const observer = new MutationObserver(() => {
        initializeAllForms();
    });

    observer.observe(document.documentElement, {
        childList: true,
        subtree: true,
    });
})();
