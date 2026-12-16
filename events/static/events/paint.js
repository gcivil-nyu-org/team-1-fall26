// Paint-chip pages: the sheet (event details and the add-event form open over the page, as the
// product brief asks), confirmations before deleting, the plan finder on the list, and the
// colour editor on the day page. Everything here is an enhancement: without it, links and forms
// still work as ordinary pages.
(function () {
    "use strict";

    function ready(fn) {
        if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fn);
        else fn();
    }

    // ---- Confirm before a destructive form submits (inline onsubmit is blocked by the CSP) ----
    function confirmBox(heading, text, keepLabel, goLabel, onGo) {
        var confirmDialog = document.getElementById("confirm");
        if (!confirmDialog || !confirmDialog.showModal) return false;
        if (!confirmDialog.dataset.ready) {
            confirmDialog.dataset.ready = "yes";
            confirmDialog.querySelectorAll("[data-close]").forEach(function (button) {
                button.addEventListener("click", function () { confirmDialog.close(); });
            });
        }
        confirmDialog.querySelector("#confirm-title").textContent = heading;
        confirmDialog.querySelector("#confirm-text").textContent = text;
        confirmDialog.querySelector("[data-keep]").textContent = keepLabel;
        var go = confirmDialog.querySelector("[data-go]");
        go.textContent = goLabel;
        go.onclick = function () {
            confirmDialog.close();
            onGo();
        };
        confirmDialog.showModal();
        confirmDialog.querySelector("[data-keep]").focus();
        return true;
    }
    function askConfirm(form, submitter) {
        return confirmBox(
            form.dataset.confirmTitle || "Are you sure?",
            form.dataset.confirm,
            form.dataset.confirmKeep || "Keep it",
            (submitter && submitter.textContent.trim()) || "Delete",
            function () {
                form.dataset.confirmed = "yes";
                if (form.requestSubmit) form.requestSubmit(submitter || undefined);
                else form.submit();
                delete form.dataset.confirmed;
            }
        );
    }
    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!form.hasAttribute("data-confirm") || form.dataset.confirmed === "yes") return;
        if (askConfirm(form, event.submitter)) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);

    // An answer about the event form (a suggestion, a review or an error) opens at the form:
    // the AI section above it would otherwise push the answer out of view.
    function showFirst(root) {
        var target = root.querySelector("[data-show-first]");
        if (target) target.scrollIntoView({ block: "start" });
    }
    ready(function () { showFirst(document); });

    // ---- The sheet ----
    ready(function () {
        var sheet = document.getElementById("sheet");
        if (!sheet || !sheet.showModal) return;
        var body = document.getElementById("sheet-body");
        var title = document.getElementById("sheet-title");
        var status = document.getElementById("sheet-status");
        var current = "", returnFocus = null, changed = false, request = null, saving = false, dirty = false;
        title.tabIndex = -1;

        // Typing into a form that saves marks the sheet as holding a draft: closing then asks first.
        function markDirty(event) {
            var form = event.target.closest && event.target.closest("form");
            if (form && (form.getAttribute("method") || "get").toLowerCase() === "post") dirty = true;
        }
        body.addEventListener("input", markDirty);
        body.addEventListener("change", markDirty);

        function closeSheet() {
            if (saving) return;
            if (!dirty) {
                sheet.close();
                return;
            }
            var discard = function () {
                dirty = false;
                sheet.close();
            };
            if (!confirmBox("Discard what you typed?", "This hasn’t been saved yet.", "Keep editing", "Discard", discard)
                && window.confirm("Discard what you typed?")) discard();
        }

        function setBusy(busy, posting) {
            saving = busy && posting;
            sheet.setAttribute("aria-busy", String(busy));
            body.querySelectorAll("button[type='submit']").forEach(function (button) { button.disabled = busy; });
        }

        function showError(message) {
            var note = document.createElement("p");
            note.className = "form-error sheet-error";
            note.setAttribute("role", "alert");
            note.textContent = message;
            body.querySelectorAll(".sheet-error").forEach(function (old) { old.remove(); });
            body.prepend(note);
        }

        // Ids inside the sheet get a prefix so they can't clash with the page underneath.
        function prefixIds(root) {
            var ids = new Map();
            root.querySelectorAll("[id]").forEach(function (el) {
                ids.set(el.id, "sheet-" + el.id);
                el.id = "sheet-" + el.id;
            });
            root.querySelectorAll("[for], [aria-labelledby], [aria-describedby], [aria-controls], [href^='#']").forEach(function (el) {
                ["for", "aria-labelledby", "aria-describedby", "aria-controls"].forEach(function (name) {
                    if (!el.hasAttribute(name)) return;
                    el.setAttribute(name, el.getAttribute(name).split(" ").map(function (id) { return ids.get(id) || id; }).join(" "));
                });
                var href = el.getAttribute("href");
                if (href && href.charAt(0) === "#" && ids.has(href.slice(1))) el.setAttribute("href", "#" + ids.get(href.slice(1)));
            });
        }

        function loadScript(url) {
            if (!url || document.querySelector('script[src="' + url + '"]')) return;
            var script = document.createElement("script");
            script.src = url;
            document.head.appendChild(script);
        }

        function render(html, url) {
            var page = new DOMParser().parseFromString(html, "text/html");
            var main = page.getElementById("main-content");
            if (!main || !page.body.classList.contains("paint")) {
                window.location.assign(url);
                return;
            }
            main.querySelectorAll("script").forEach(function (script) { script.remove(); });
            var heading = main.querySelector("h1");
            title.textContent = heading ? heading.textContent.trim() : page.title.split(" | ")[0];
            prefixIds(main);
            body.replaceChildren.apply(body, Array.prototype.map.call(main.childNodes, function (node) {
                return document.importNode(node, true);
            }));
            current = url;
            if (window.syncmilyClocks) window.syncmilyClocks(body);
            if (body.querySelector("[data-event-form]")) {
                loadScript(sheet.dataset.locationScript);
                if (sheet.dataset.progressiveScript) loadScript(sheet.dataset.progressiveScript);
                if (sheet.dataset.ocrScript) loadScript(sheet.dataset.ocrScript);
            }
            sheet.scrollTop = 0;
            // Only an error on show: the scan panel keeps an empty, hidden one.
            var focus = Array.prototype.find.call(
                body.querySelectorAll(".form-error, .errorlist, [aria-invalid='true']"),
                function (el) { return el.getClientRects().length > 0; }
            );
            if (focus && !focus.matches("input, select, textarea")) focus.tabIndex = -1;
            if (!focus) focus = body.querySelector("[data-autofocus]") || title;
            focus.focus({ preventScroll: true });
            showFirst(body);
            if (status) status.textContent = title.textContent + " is open.";
            var toast = body.querySelector(".toast");
            if (status && toast) status.textContent = toast.textContent + " " + status.textContent;
        }

        function load(url, options) {
            if (request) request.abort();
            var mine = new AbortController();
            request = mine;
            var posting = !!(options && options.method === "POST");
            setBusy(true, posting);
            fetch(url, Object.assign({ credentials: "same-origin", signal: mine.signal }, options || {}))
                .then(function (response) {
                    if (new URL(response.url).pathname === "/accounts/login/") {
                        window.location.assign(response.url);
                        return null;
                    }
                    if (!response.ok) {
                        throw new Error(response.status === 403 || response.status === 404
                            ? "This isn’t available to you any more. Close this and reload the page."
                            : "Something went wrong. Your details are still here, so try again.");
                    }
                    if (posting && response.redirected) changed = true;
                    if (!posting || response.redirected) dirty = false;
                    return response.text().then(function (html) {
                        if (request === mine && sheet.open) render(html, response.url);
                    });
                })
                .catch(function (error) {
                    if (error.name === "AbortError") return;
                    showError(error instanceof TypeError ? "Couldn’t reach Syncmily. Your details are still here, so try again." : error.message);
                })
                .finally(function () {
                    if (request === mine) {
                        request = null;
                        setBusy(false, false);
                    }
                });
        }

        function open(link) {
            returnFocus = link;
            changed = false;
            dirty = false;
            title.textContent = link.dataset.sheetTitle || "Opening…";
            body.replaceChildren();
            sheet.showModal();
            title.focus();
            load(link.href);
        }

        document.addEventListener("click", function (event) {
            var link = event.target.closest("a[data-dialog]");
            if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            if (new URL(link.href, window.location.href).origin !== window.location.origin) return;
            event.preventDefault();
            if (sheet.open) load(link.href);
            else open(link);
        });

        document.addEventListener("submit", function (event) {
            var form = event.target;
            if (!sheet.open || !body.contains(form) || form.hasAttribute("data-full-page")) return;
            event.preventDefault();
            if (sheet.getAttribute("aria-busy") === "true") return;
            var data = new FormData(form);
            if (event.submitter && event.submitter.name) data.append(event.submitter.name, event.submitter.value);
            var method = (form.getAttribute("method") || "get").toUpperCase();
            var url = new URL(form.getAttribute("action") || current, window.location.href);
            if (method === "GET") {
                url.search = new URLSearchParams(data).toString();
                load(url.href);
            } else {
                load(url.href, { method: "POST", body: data });
            }
        });

        sheet.querySelector("[data-close]").addEventListener("click", closeSheet);
        // On its own page "Done" is a link back to the day; here it closes the sheet.
        body.addEventListener("click", function (event) {
            if (!event.target.closest("[data-sheet-done]")) return;
            event.preventDefault();
            closeSheet();
        });
        sheet.addEventListener("cancel", function (event) {
            if (!saving && !dirty) return;
            event.preventDefault();
            closeSheet();
        });
        sheet.addEventListener("click", function (event) {
            if (event.target !== sheet || saving) return;
            var box = sheet.getBoundingClientRect();
            if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) closeSheet();
        });
        sheet.addEventListener("close", function () {
            if (request) request.abort();
            if (changed) {
                window.location.reload();
                return;
            }
            if (returnFocus && returnFocus.isConnected) returnFocus.focus();
        });
    });

    // ---- The event page's small menus (Directions, More). The sheet swaps its content, so these
    // listen on the document. Escape closes the menu first, and only then the sheet. ----
    function closeEventMenus(except) {
        var closed = null;
        document.querySelectorAll("[data-event-pop][open]").forEach(function (menu) {
            if (menu === except) return;
            menu.open = false;
            closed = menu;
        });
        return closed;
    }
    document.addEventListener("click", function (event) {
        var menu = event.target.closest && event.target.closest("[data-event-pop]");
        // Picking something closes its own menu too.
        closeEventMenus(menu && !event.target.closest("a") ? menu : null);
    });
    document.addEventListener("focusin", function (event) {
        // Safari doesn't focus a tapped link, it focuses the sheet around the menu. Closing the menu
        // then would hide the link before the tap lands.
        if (event.target.querySelector("[data-event-pop][open]")) return;
        closeEventMenus(event.target.closest("[data-event-pop]"));
    });
    document.addEventListener("keydown", function (event) {
        if (event.key !== "Escape") return;
        var menu = closeEventMenus(null);
        if (!menu) return;
        event.preventDefault();
        event.stopPropagation();
        menu.querySelector("summary").focus();
    }, true);

    // ---- The kid's "Your day" pop-up: opens by itself on the first visit of the day and from the
    // "Your day" button. Closing it in any way (Got it, the X, Escape) tells the server once, so it
    // stays closed until tomorrow. Without script the dashboard still shows the same plans. ----
    ready(function () {
        var day = document.getElementById("my-day");
        if (!day || !day.showModal) return;
        var form = day.querySelector(".my-day-actions");
        var title = document.getElementById("my-day-title");
        var opener = document.querySelector("[data-open-my-day]");
        var returnFocus = null, told = false;
        function open(from) {
            returnFocus = from || null;
            day.showModal();
            title.focus({ preventScroll: true });
        }
        if (opener) {
            opener.hidden = false;
            opener.addEventListener("click", function () { open(opener); });
        }
        day.querySelector("[data-close]").addEventListener("click", function () { day.close(); });
        form.addEventListener("submit", function (event) {
            event.preventDefault();
            day.close();
        });
        day.addEventListener("close", function () {
            if (!told) {
                told = true;
                fetch(form.action, {
                    method: "POST", body: new FormData(form), credentials: "same-origin",
                    headers: { "X-Requested-With": "fetch" },
                }).catch(function () { told = false; });
            }
            var target = returnFocus && returnFocus.isConnected ? returnFocus : opener;
            if (target && !target.hidden) target.focus();
        });
        // Parents change how a plan is reached right here. Picking a mode shows Confirm; nothing is
        // saved until they press it.
        day.querySelectorAll("form[data-transport-mode]").forEach(function (modeForm) {
            var select = modeForm.querySelector("select");
            var confirmButton = modeForm.querySelector("[data-mode-confirm]");
            var status = modeForm.querySelector("[role='status']");
            var saved = select.value;
            confirmButton.hidden = true;
            select.addEventListener("change", function () {
                confirmButton.hidden = select.value === saved;
                status.textContent = "";
            });
            modeForm.addEventListener("submit", function (event) {
                event.preventDefault();
                if (confirmButton.disabled) return;
                confirmButton.disabled = true;
                status.textContent = "Saving…";
                fetch(modeForm.action, {
                    method: "POST", body: new FormData(modeForm), credentials: "same-origin",
                    headers: { "X-Requested-With": "fetch" },
                }).then(function (response) {
                    if (!response.ok) throw new Error(String(response.status));
                    saved = select.value;
                    confirmButton.hidden = true;
                    status.textContent = "Saved";
                }).catch(function () {
                    status.textContent = "Couldn’t save. Try again.";
                }).finally(function () {
                    confirmButton.disabled = false;
                });
            });
        });
        if (day.hasAttribute("data-auto-open")) open(null);
    });

    // ---- The plan finder on the schedule list ----
    ready(function () {
        var input = document.querySelector("[data-find-input]");
        if (!input) return;
        var empty = document.getElementById("find-empty");
        function fold(text) {
            return String(text || "")
                .normalize("NFKD")
                .replace(/[\u0300-\u036f]/g, "")
                .toLocaleLowerCase();
        }
        function applyFilter() {
            var words = fold(input.value).split(/\s+/).filter(Boolean);
            var shown = 0;
            document.querySelectorAll("[data-find-item]").forEach(function (row) {
                var text = fold(row.textContent);
                var match = words.every(function (word) {
                    return text.indexOf(word) >= 0;
                });
                row.hidden = !match;
                if (match) shown++;
            });
            document.querySelectorAll("[data-find-group]").forEach(function (heading) {
                var next = heading.nextElementSibling, any = false;
                while (next && !next.hasAttribute("data-find-group")) {
                    if (next.hasAttribute("data-find-item") && !next.hidden) any = true;
                    next = next.nextElementSibling;
                }
                heading.hidden = !any;
            });
            if (empty) empty.hidden = shown > 0;
        }
        input.addEventListener("input", applyFilter);
        if (input.value && input.value.trim()) applyFilter();
    });

    // ---- The colour editor: start each picker on the colour the member is drawn in now, and only
    // send the ones that changed, so untouched members keep following the family's deck. ----
    ready(function () {
        var canvas = document.createElement("canvas").getContext("2d");
        function hex(colour) {
            if (!canvas || !colour) return "";
            canvas.fillStyle = "transparent";
            canvas.fillStyle = colour;
            return /^#[0-9a-f]{6}$/i.test(canvas.fillStyle) ? canvas.fillStyle : "";
        }
        document.querySelectorAll("form[data-colours]").forEach(function (form) {
            var inputs = form.querySelectorAll('input[type="color"]');
            inputs.forEach(function (input) {
                if (input.hasAttribute("data-deck")) {
                    var deck = hex(getComputedStyle(input.closest("[data-hue]")).getPropertyValue("--s4").trim());
                    if (deck) input.value = deck;
                }
                input.dataset.initial = input.value;
            });
            // Hex codes beside the pickers: typing one moves the picker, moving the picker
            // rewrites the code. Only the picker is sent, so the server check stays the same.
            form.querySelectorAll("[data-hex]").forEach(function (field) {
                var picker = field.closest(".colour-item, .member-colour").querySelector('input[type="color"]');
                if (!picker) return;
                function show() { field.value = picker.value.toUpperCase(); field.setCustomValidity(""); }
                function typed() {
                    var value = field.value.trim();
                    if (value && value.charAt(0) !== "#") value = "#" + value;
                    return /^#[0-9a-f]{6}$/i.test(value) ? value.toLowerCase() : "";
                }
                function apply(eventName) {
                    var value = typed();
                    if (!value) return false;
                    picker.value = value;
                    picker.dispatchEvent(new Event(eventName, { bubbles: true }));
                    return true;
                }
                function follow() { if (document.activeElement !== field) show(); }
                field.hidden = false;
                show();
                picker.addEventListener("input", follow);
                picker.addEventListener("change", follow);
                field.addEventListener("input", function () { apply("input"); });
                field.addEventListener("change", function () {
                    if (apply("change")) show();
                    else field.setCustomValidity("Use a hex code like #4A6FD8.");
                });
                field.addEventListener("keydown", function (event) {
                    if (event.key !== "Enter") return;
                    event.preventDefault();
                    field.dispatchEvent(new Event("change", { bubbles: true }));
                });
            });
            form.addEventListener("submit", function () {
                inputs.forEach(function (input) { input.disabled = input.value === input.dataset.initial; });
            });
            // The header's Individual colors save as soon as the picker closes: only that
            // member's colour is sent, then the page reloads so every chip shows it.
            if (form.hasAttribute("data-autosave")) {
                inputs.forEach(function (input) {
                    input.addEventListener("change", function () {
                        if (input.value === input.dataset.initial) return;
                        var data = new FormData();
                        data.append("csrfmiddlewaretoken", form.querySelector("[name=csrfmiddlewaretoken]").value);
                        data.append("next", form.querySelector("[name=next]").value);
                        data.append(input.name, input.value);
                        fetch(form.action, {
                            method: "POST", body: data, credentials: "same-origin",
                            headers: { "X-Requested-With": "fetch" },
                        }).then(function (response) {
                            if (!response.ok) throw new Error(String(response.status));
                            location.reload();
                        }).catch(function () {
                            input.value = input.dataset.initial;
                        });
                    });
                });
            }
            window.addEventListener("pageshow", function () {
                inputs.forEach(function (input) { input.disabled = false; });
            });
        });
    });

    // ---- Day view: right-click an empty time to add an event that starts there. The menu
    // follows the WAI-ARIA menu pattern: arrows move, Enter opens, Esc closes and returns
    // focus. Shift+F10 or the context-menu key opens it on a focused member's day. ----
    ready(function () {
        var grid = document.querySelector(".daygrid[data-add-at]");
        if (!grid) return;
        var marks = Array.prototype.map.call(grid.querySelectorAll(".axis [data-axis]"), function (mark) {
            var parts = mark.dataset.clock.split(":");
            return { top: parseFloat(mark.style.top), minutes: (+parts[0] || 24) * 60 + (+parts[1] || 0) };
        }).sort(function (a, b) { return a.top - b.top; });
        if (marks.length < 2) return;
        // The last mark is midnight at the bottom edge: count it as 24:00, not 00:00.
        marks.forEach(function (mark, i) { if (i < marks.length - 1 && mark.minutes === 24 * 60) mark.minutes = 0; });

        var menu = document.createElement("div");
        menu.className = "slot-menu";
        menu.setAttribute("role", "menu");
        menu.hidden = true;
        var item = document.createElement("a");
        item.setAttribute("role", "menuitem");
        item.setAttribute("data-dialog", "");
        item.setAttribute("tabindex", "-1");
        menu.appendChild(item);
        // Inside the page's main landmark, so screen readers find it with the day.
        (grid.closest("main") || document.body).appendChild(menu);
        var returnTo = null;

        function minutesAt(percent) {
            for (var i = 0; i < marks.length - 1; i++) {
                var a = marks[i], b = marks[i + 1];
                if (percent < b.top || i === marks.length - 2) {
                    var share = Math.max(0, Math.min(1, (percent - a.top) / (b.top - a.top)));
                    var minutes = a.minutes + share * (b.minutes - a.minutes);
                    return Math.min(Math.floor(minutes / 30) * 30, 23 * 60 + 30);
                }
            }
            return marks[0].minutes;
        }
        function label(minutes) {
            var h = Math.floor(minutes / 60), m = minutes % 60, mm = (m < 10 ? "0" : "") + m;
            if (document.documentElement.dataset.clock === "24") return (h < 10 ? "0" : "") + h + ":" + mm;
            return ((h + 11) % 12 + 1) + ":" + mm + " " + (h < 12 ? "AM" : "PM");
        }
        function close(restore) {
            if (menu.hidden) return;
            menu.hidden = true;
            if (restore && returnTo) returnTo.focus();
        }
        function open(minutes, x, y, from) {
            var h = Math.floor(minutes / 60), m = minutes % 60;
            var value = (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
            item.href = grid.dataset.addAt + "&time=" + value;
            item.textContent = "Add event at " + label(minutes);
            returnTo = from;
            menu.hidden = false;
            var box = menu.getBoundingClientRect();
            menu.style.left = Math.min(x, window.innerWidth - box.width - 8) + "px";
            menu.style.top = Math.min(y, window.innerHeight - box.height - 8) + "px";
            item.focus();
        }

        grid.addEventListener("contextmenu", function (event) {
            var track = event.target.closest(".track");
            // Plans keep the browser's own menu (open in a new tab, copy link…).
            if (!track || event.target.closest("a, .plan")) return;
            event.preventDefault();
            var box = track.getBoundingClientRect();
            var percent = (event.clientY - box.top) / box.height * 100;
            open(minutesAt(percent), event.clientX, event.clientY, track);
        });
        grid.addEventListener("keydown", function (event) {
            var track = event.target.closest(".track");
            if (!track || event.target !== track) return;
            if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return;
            event.preventDefault();
            // From the keyboard: the next half hour from now if the day shows it, else its first hour.
            var now = new Date(), minutes = now.getHours() * 60 + now.getMinutes();
            var first = marks[0].minutes, start = Math.ceil(minutes / 30) * 30;
            var target = grid.querySelector(".now") && start < 24 * 60 ? start : first;
            var box = track.getBoundingClientRect();
            open(Math.max(target, first), box.left + 12, box.top + 12, track);
        });
        menu.addEventListener("keydown", function (event) {
            if (event.key === "Escape") { event.preventDefault(); close(true); }
            else if (event.key === "Tab") { close(false); }
            else if (["ArrowDown", "ArrowUp", "Home", "End"].indexOf(event.key) >= 0) { event.preventDefault(); item.focus(); }
            else if (event.key === " ") { event.preventDefault(); item.click(); }
        });
        item.addEventListener("click", function () { close(false); });
        document.addEventListener("pointerdown", function (event) { if (!menu.contains(event.target)) close(false); });
        window.addEventListener("scroll", function () { close(false); }, { passive: true });
        window.addEventListener("resize", function () { close(false); });
    });

    // ---- Checklist items and the Automatic sync switch reload the page. Come back to the same
    // spot instead of the top, unless the reload carries an error to read. ----
    ready(function () {
        var list = document.querySelector(".checklist, .auto-sync");
        if (!list) return;
        var key = "syncmily-scroll:" + window.location.pathname;
        try {
            var saved = window.sessionStorage.getItem(key);
            window.sessionStorage.removeItem(key);
            if (saved !== null && !document.querySelector(".flash-error")) window.scrollTo(0, Number(saved));
            list.addEventListener("submit", function () {
                window.sessionStorage.setItem(key, String(Math.round(window.scrollY)));
            });
        } catch (error) { /* storage is off: the page still works, it just opens at the top */ }
    });

    // ---- Deleted event Back / bfcache protection: never leave the user on a stale
    // Detail, Edit, or Delete page (or stranded on a 404 after deleting) when navigating Back. ----
    ready(function () {
        var KEY_PREFIX = "syncmily-deleted-event:";
        function readDeleted(pk) {
            try { return window.localStorage.getItem(KEY_PREFIX + pk); } catch (e) { return null; }
        }
        function writeDeleted(pk, url) {
            try { window.localStorage.setItem(KEY_PREFIX + pk, url || "/accounts/dashboard/"); } catch (e) {}
        }
        function isBackForward() {
            try {
                var nav = window.performance && window.performance.getEntriesByType
                    ? window.performance.getEntriesByType("navigation")
                    : [];
                return Boolean(nav && nav[0] && nav[0].type === "back_forward");
            } catch (e) { return false; }
        }

        function replacePage(url) {
            var target;
            try {
                target = new URL(url || "/accounts/dashboard/", window.location.origin);
                if (target.origin !== window.location.origin) {
                    target = new URL("/accounts/dashboard/", window.location.origin);
                }
            } catch (e) {
                target = new URL("/accounts/dashboard/", window.location.origin);
            }
            var next = target.pathname + target.search + target.hash;
            try {
                if (window.history && window.history.replaceState) {
                    window.history.replaceState(null, "", next);
                    window.location.reload();
                    return;
                }
            } catch (e) {}
            window.location.assign(next);
        }

        var marker = document.querySelector("[data-deleted-event]");
        if (marker && marker.dataset.deletedEvent) {
            writeDeleted(marker.dataset.deletedEvent, marker.dataset.deletedRedirect);
        }

        var resource = document.querySelector("[data-event-resource]");
        if (resource && (!resource.closest || !resource.closest("#sheet-body"))) {
            var pk = resource.dataset.eventResource;
            var fallbackUrl = resource.dataset.eventScheduleUrl || "/accounts/dashboard/";
            var knownDeleted = readDeleted(pk);
            if (knownDeleted) {
                replacePage(knownDeleted);
                return;
            }
            window.addEventListener("storage", function (event) {
                if (event.key === KEY_PREFIX + pk && event.newValue) {
                    replacePage(event.newValue);
                }
            });
            window.addEventListener("pageshow", function (event) {
                var saved = readDeleted(pk);
                if (saved) {
                    replacePage(saved);
                    return;
                }
                if (!event.persisted && !isBackForward()) return;
                fetch(window.location.href, { credentials: "same-origin", cache: "no-store" })
                    .then(function (response) {
                        if (response.status === 404 || response.status === 403) {
                            replacePage(fallbackUrl);
                        }
                    })
                    .catch(function () {});
            });
            return;
        }

        // On a 404 page for an event route reached via Back navigation or after deletion,
        // send the user back to the calendar/schedule instead of leaving them on a 404.
        if (document.querySelector(".auth-body")) {
            var match = /^\/events\/(\d+)\/(?:edit\/|delete\/)?$/.exec(window.location.pathname);
            if (match) {
                var deletedRedirect = readDeleted(match[1]);
                if (deletedRedirect || isBackForward()) {
                    replacePage(deletedRedirect || "/accounts/dashboard/");
                }
            }
        }
    });

    // ---- Back button after a create form (#213). The browser can show pages again from
    // its back/forward cache even with no-store, so Back from a new checklist showed the
    // form already sent, and then a list without the new checklist. A form marked
    // data-once-form="<url>" that was sent in this tab is swapped for that url when Back
    // or Forward reaches it; a page marked data-fresh-on-back reloads when it comes
    // back from the cache. ----
    ready(function () {
        function cameBack(event) {
            if (event && event.persisted) return true;
            try {
                var nav = window.performance.getEntriesByType("navigation");
                return Boolean(nav && nav[0] && nav[0].type === "back_forward");
            } catch (e) { return false; }
        }
        function store() {
            try { return window.sessionStorage; } catch (e) { return null; }
        }

        var form = document.querySelector("form[data-once-form]");
        if (form && !(form.closest && form.closest("#sheet-body"))) {
            var key = "syncmily:sent:" + window.location.pathname;
            var leave = function (event) {
                var s = store();
                if (!s) return;
                if (!cameBack(event)) {
                    s.removeItem(key);
                } else if (s.getItem(key)) {
                    s.removeItem(key);
                    // replace, not href: the sent form must leave the history. Only a
                    // same-origin page, like the server-rendered list url.
                    var target;
                    try {
                        target = new URL(form.getAttribute("data-once-form"), window.location.origin);
                    } catch (e) { return; }
                    if (target.origin === window.location.origin) {
                        window.location.replace(target.href);
                    }
                }
            };
            leave(null);
            window.addEventListener("pageshow", function (event) {
                if (event.persisted) leave(event);
            });
            form.addEventListener("submit", function () {
                var s = store();
                if (s) s.setItem(key, "1");
            });
        }

        if (document.querySelector("[data-fresh-on-back]")) {
            window.addEventListener("pageshow", function (event) {
                if (event.persisted) window.location.reload();
            });
        }
    });
})();
