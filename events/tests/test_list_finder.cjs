const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../static/events/paint.js"),
    "utf8"
);

function setupFinder(groups) {
    const inputListeners = [];
    const input = {
        value: "",
        matches: (s) => s === "[data-find-input]",
        addEventListener(type, fn) {
            if (type === "input") inputListeners.push(fn);
        },
    };
    const empty = { id: "find-empty", hidden: true };

    const flat = [];
    for (const group of groups) {
        const heading = {
            textContent: group.heading,
            hidden: false,
            hasAttribute: (name) => name === "data-find-group",
            matches: (s) => s === "[data-find-group]",
            nextElementSibling: null,
        };
        flat.push(heading);
        for (const itemText of group.items) {
            const row = {
                textContent: itemText,
                hidden: false,
                hasAttribute: (name) => name === "data-find-item",
                matches: (s) => s === "[data-find-item]",
                nextElementSibling: null,
            };
            flat.push(row);
        }
    }
    for (let i = 0; i < flat.length - 1; i++) {
        flat[i].nextElementSibling = flat[i + 1];
    }

    const doc = {
        readyState: "complete",
        documentElement: { dataset: {} },
        body: { classList: { contains: () => true } },
        addEventListener() {},
        getElementById: (id) => (id === "find-empty" ? empty : null),
        querySelector(selector) {
            if (selector === "[data-find-input]") return input;
            return null;
        },
        querySelectorAll(selector) {
            return flat.filter((el) => el.matches(selector));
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

    vm.runInNewContext(script, {
        document: doc,
        window: {
            location: { href: "https://syncmily.test/events/", pathname: "/events/", origin: "https://syncmily.test" },
            addEventListener() {},
            performance: { getEntriesByType: () => [] },
        },
        location: { href: "https://syncmily.test/events/", pathname: "/events/" },
        URL,
        URLSearchParams,
        FormData: class {},
        Event: class {},
        AbortController: class {},
        Map,
    });

    const rows = flat.filter((el) => el.hasAttribute("data-find-item"));
    const headings = flat.filter((el) => el.hasAttribute("data-find-group"));

    return {
        rows,
        headings,
        empty,
        search(q) {
            input.value = q;
            for (const fn of inputListeners) fn();
        },
    };
}

test("plan finder supports multi-term cross-field, accent-insensitive, case, and whitespace queries", () => {
    const finder = setupFinder([
        {
            heading: "Saturday 12 December",
            items: [
                "K test4 kid piano Kid5 · Music Room 1:00 PM",
                'T test4 picnic & "q" 🎉 café (kids <5 free) Whole family · Riverside Park 3:00 PM',
            ],
        },
        {
            heading: "Sunday 13 December",
            items: [
                "A Morning cafe meetup Alex · Downtown · Drop-off: Sam 9:00 AM",
                "S Soccer practice Kid5 · Field 10:00 AM",
            ],
        },
    ]);

    // Multi-term across title + member
    finder.search("piano Kid5");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [true, false, false, false]
    );
    assert.deepEqual(
        finder.headings.map((h) => !h.hidden),
        [true, false]
    );
    assert.equal(finder.empty.hidden, true);

    // Extra whitespace + reversed order + case variation
    finder.search("  KID5   PIANO  ");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [true, false, false, false]
    );

    // Unaccented "cafe" matches both "café" and "cafe"
    finder.search("cafe");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [false, true, true, false]
    );
    assert.deepEqual(
        finder.headings.map((h) => !h.hidden),
        [true, true]
    );

    // Accented "café" matches both "café" and "cafe"
    finder.search("café");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [false, true, true, false]
    );

    // Case variation
    finder.search("CaFé");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [false, true, true, false]
    );

    // Cross-field title + driver
    finder.search("meetup Sam");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [false, false, true, false]
    );

    // No matches shows empty message and hides all group headings
    finder.search("dentist");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [false, false, false, false]
    );
    assert.deepEqual(
        finder.headings.map((h) => !h.hidden),
        [false, false]
    );
    assert.equal(finder.empty.hidden, false);

    // Clearing restores all
    finder.search("   ");
    assert.deepEqual(
        finder.rows.map((r) => !r.hidden),
        [true, true, true, true]
    );
    assert.equal(finder.empty.hidden, true);
});
