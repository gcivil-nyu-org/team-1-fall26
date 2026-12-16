const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../static/events/paint.js"),
    "utf8"
);

function runPaint({
    pathname,
    navType = "navigate",
    elements = [],
    storageData = {},
    fetchStatus = 200,
}) {
    const replacedUrls = [];
    const storageMap = new Map(Object.entries(storageData));
    const docListeners = new Map();
    const winListeners = new Map();

    const doc = {
        readyState: "complete",
        documentElement: { dataset: {} },
        body: { classList: { contains: () => true } },
        addEventListener(type, fn) {
            if (!docListeners.has(type)) docListeners.set(type, []);
            docListeners.get(type).push(fn);
        },
        getElementById() {
            return null;
        },
        querySelector(selector) {
            return (
                elements.find((el) => el.matches && el.matches(selector)) || null
            );
        },
        querySelectorAll(selector) {
            return elements.filter((el) => el.matches && el.matches(selector));
        },
        createElement() {
            return {
                getContext: () => null,
                setAttribute() {},
                appendChild() {},
                addEventListener() {},
            };
        },
    };

    const win = {
        location: {
            href: `https://syncmily.test${pathname}`,
            pathname,
            origin: "https://syncmily.test",
            reload() {
                replacedUrls.push(this.pathname + (this.search || ""));
            },
            assign(url) {
                replacedUrls.push(url);
            },
        },
        history: {
            replaceState(_state, _title, url) {
                const parsed = new URL(url, "https://syncmily.test");
                win.location.pathname = parsed.pathname;
                win.location.search = parsed.search;
                win.location.href = parsed.href;
            },
        },
        localStorage: {
            getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
            setItem: (k, v) => storageMap.set(k, String(v)),
            removeItem: (k) => storageMap.delete(k),
        },
        performance: {
            getEntriesByType(type) {
                return type === "navigation" ? [{ type: navType }] : [];
            },
        },
        addEventListener(type, fn) {
            if (!winListeners.has(type)) winListeners.set(type, []);
            winListeners.get(type).push(fn);
        },
    };

    const fetchCalls = [];
    const fetch = (url, opts) => {
        fetchCalls.push({ url, opts });
        return Promise.resolve({ status: fetchStatus, ok: fetchStatus < 400 });
    };

    vm.runInNewContext(script, {
        document: doc,
        window: win,
        location: win.location,
        fetch,
        URL,
        URLSearchParams,
        FormData: class {},
        Event: class {},
        AbortController: class {},
        Map,
    });

    return {
        replacedUrls,
        storageMap,
        fetchCalls,
        dispatchDocument(type, event) {
            for (const fn of docListeners.get(type) || []) fn(event);
        },
        async dispatchWindow(type, event = {}) {
            for (const fn of winListeners.get(type) || []) {
                await fn(event);
            }
        },
    };
}

test("schedule page records deleted event and 404 Back navigation redirects safely", () => {
    const marker = {
        dataset: {
            deletedEvent: "42",
            deletedRedirect: "/events/workspaces/ws-1/?date=2026-11-05&view=day",
        },
        matches: (s) => s === "[data-deleted-event]",
    };
    const res1 = runPaint({
        pathname: "/events/workspaces/ws-1/",
        elements: [marker],
    });
    assert.equal(
        res1.storageMap.get("syncmily-deleted-event:42"),
        "/events/workspaces/ws-1/?date=2026-11-05&view=day"
    );

    // Browser Back lands on /events/42/edit/ 404 page
    const res2 = runPaint({
        pathname: "/events/42/edit/",
        navType: "back_forward",
        elements: [{ matches: (s) => s === ".auth-body" }],
        storageData: Object.fromEntries(res1.storageMap),
    });
    assert.deepEqual(res2.replacedUrls, [
        "/events/workspaces/ws-1/?date=2026-11-05&view=day",
    ]);

    // Direct navigation to unknown /events/999/ stays on 404
    const res3 = runPaint({
        pathname: "/events/999/",
        navType: "navigate",
        elements: [{ matches: (s) => s === ".auth-body" }],
    });
    assert.deepEqual(res3.replacedUrls, []);
});

test("bfcache pageshow or cross-tab deletion redirects off deleted event page", async () => {
    const resourceEl = {
        dataset: {
            eventResource: "42",
            eventScheduleUrl: "/events/workspaces/ws-1/?view=day",
        },
        closest: () => null,
        matches: (s) => s === "[data-event-resource]",
    };

    const res = runPaint({
        pathname: "/events/42/edit/",
        elements: [resourceEl],
        fetchStatus: 404,
    });
    assert.deepEqual(res.replacedUrls, []);

    // Simulate bfcache Back restore after another tab deleted event 42
    await res.dispatchWindow("pageshow", { persisted: true });
    // Flush microtasks for fetch().then()
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(res.fetchCalls[0].opts.cache, "no-store");
    assert.deepEqual(res.replacedUrls, ["/events/workspaces/ws-1/?view=day"]);

    // Simulate cross-tab storage notification while Edit page is open
    const resTab = runPaint({
        pathname: "/events/42/delete/",
        elements: [resourceEl],
    });
    await resTab.dispatchWindow("storage", {
        key: "syncmily-deleted-event:42",
        newValue: "/events/workspaces/ws-1/?date=2026-11-05",
    });
    assert.deepEqual(resTab.replacedUrls, [
        "/events/workspaces/ws-1/?date=2026-11-05",
    ]);
});

test("the Directions menu stays open when focus lands on the sheet around it", () => {
    const menu = {
        open: true,
        matches: (s) => s === "[data-event-pop][open]" && menu.open,
    };
    const page = runPaint({ pathname: "/events/", elements: [menu] });
    // iPhone Safari: tapping a map link focuses the sheet, before the click.
    const sheet = { querySelector: () => menu, closest: () => null };
    page.dispatchDocument("focusin", { target: sheet });
    assert.equal(menu.open, true);

    // Focus moving to something else on the page still closes it.
    const elsewhere = { querySelector: () => null, closest: () => null };
    page.dispatchDocument("focusin", { target: elsewhere });
    assert.equal(menu.open, false);
});
