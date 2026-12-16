const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../static/events/progressive_event_form.js"),
    "utf8"
);

class FakeElement {
    constructor(tagName, attrs = {}) {
        this.tagName = tagName.toUpperCase();
        this.children = [];
        this.parentNode = null;
        this.dataset = {};
        this.attributes = {};
        this.listeners = new Map();
        this.hidden = false;
        this.checked = false;
        this.value = "";
        this._textContent = "";
        this.options = [];
        this.selectedIndex = 0;

        for (const [k, v] of Object.entries(attrs)) {
            this.setAttribute(k, v);
        }
    }

    get textContent() {
        if (this.children.length === 0) {
            return this._textContent;
        }
        return this.children.map((c) => c.textContent).join("");
    }

    set textContent(val) {
        this._textContent = String(val ?? "");
        this.children = [];
    }

    get childNodes() {
        return this.children;
    }

    append(...nodes) {
        for (const node of nodes) {
            if (typeof node === "string") {
                this.children.push({
                    textContent: node,
                    matches: () => false,
                    querySelectorAll: () => [],
                });
            } else {
                node.parentNode = this;
                this.children.push(node);
            }
        }
    }

    appendChild(node) {
        this.append(node);
        return node;
    }

    replaceChildren(...nodes) {
        this.children = [];
        this._textContent = "";
        this.append(...nodes);
    }

    setAttribute(name, value) {
        const str = String(value);
        this.attributes[name] = str;
        if (name === "hidden") this.hidden = true;
        if (name === "checked") this.checked = true;
        if (name === "value") this.value = str;
        if (name.startsWith("data-")) {
            const camel = name
                .slice(5)
                .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            this.dataset[camel] = str;
        }
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name)
            ? this.attributes[name]
            : null;
    }

    hasAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name);
    }

    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
    }

    dispatchEvent(event) {
        event.target = event.target || this;
        let node = this;
        while (node) {
            const handlers = node.listeners.get(event.type) || [];
            for (const fn of handlers) {
                fn.call(node, event);
            }
            node = event.bubbles ? node.parentNode : null;
        }
    }

    closest(selector) {
        let node = this;
        while (node) {
            if (node.matches && node.matches(selector)) return node;
            node = node.parentNode;
        }
        return null;
    }

    matches(selector) {
        return selector.split(",").some((part) => {
            const s = part.trim();
            if (!s) return false;
            if (s === 'input[name="participants"]:checked') {
                return (
                    this.tagName === "INPUT" &&
                    this.getAttribute("name") === "participants" &&
                    this.checked
                );
            }
            if (s === 'input[name="participants"]') {
                return (
                    this.tagName === "INPUT" &&
                    this.getAttribute("name") === "participants"
                );
            }
            const attrMatch = s.match(/^([a-z]+)?\[([^=\]]+)(?:="([^"]*)")?\]$/i);
            if (attrMatch) {
                const [, tag, attr, val] = attrMatch;
                if (tag && this.tagName !== tag.toUpperCase()) return false;
                if (!this.hasAttribute(attr)) return false;
                if (val !== undefined && this.getAttribute(attr) !== val) {
                    return false;
                }
                return true;
            }
            if (s.startsWith(".")) {
                const cls = (this.getAttribute("class") || "").split(/\s+/);
                return cls.includes(s.slice(1));
            }
            return this.tagName === s.toUpperCase();
        });
    }

    querySelectorAll(selector) {
        const out = [];
        const walk = (node) => {
            for (const child of node.children || []) {
                if (child.matches && child.matches(selector)) out.push(child);
                if (child.children) walk(child);
            }
        };
        walk(this);
        return out;
    }

    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }
}

function buildFormDom() {
    const form = new FakeElement("form", {
        "data-event-form": "",
        id: "event-form",
    });

    const title = new FakeElement("input", { name: "title", value: "Picnic" });
    const date = new FakeElement("input", { name: "date", value: "2026-12-05" });
    const startTime = new FakeElement("input", {
        name: "start_time",
        value: "10:00",
    });
    const endTime = new FakeElement("input", {
        name: "end_time",
        value: "12:00",
    });
    const endDate = new FakeElement("input", { name: "end_date", value: "" });
    const toggleEndDate = new FakeElement("input", {
        type: "checkbox",
        "data-toggle-end-date": "",
    });
    const endDateField = new FakeElement("div", {
        "data-end-date-field": "",
        hidden: "",
    });
    endDateField.append(endDate);
    const timesContainer = new FakeElement("div", {
        "data-progressive-times": "",
    });
    const endTimeField = new FakeElement("div", { class: "field field-end-time" });
    const endTimeError = new FakeElement("ul", {
        "data-end-time-error": "",
        hidden: "",
    });
    endTimeError.textContent = "End time must be later than start time.";
    endTime.setCustomValidity = (message) => {
        endTime.problem = message;
    };
    endTimeField.append(endTime, endTimeError);
    timesContainer.append(startTime, endTimeField, toggleEndDate, endDateField);

    const tzInput = new FakeElement("input", {
        type: "hidden",
        name: "timezone",
        value: "America/New_York",
    });

    const whoPick = new FakeElement("fieldset", { class: "who-pick" });
    const p1Label = new FakeElement("label");
    const p1Check = new FakeElement("input", {
        type: "checkbox",
        name: "participants",
        value: "1",
    });
    const p1Name = new FakeElement("span", { translate: "no" });
    p1Name.textContent = "Alex";
    p1Label.append(p1Check, p1Name);

    const p2Label = new FakeElement("label");
    const p2Check = new FakeElement("input", {
        type: "checkbox",
        name: "participants",
        value: "2",
    });
    const p2Name = new FakeElement("span", { translate: "no" });
    p2Name.textContent = "Kid5";
    p2Label.append(p2Check, p2Name);
    whoPick.append(p1Label, p2Label);

    const location = new FakeElement("input", {
        name: "location",
        value: "Central Park",
    });
    const lat = new FakeElement("input", { name: "latitude", value: "" });
    const lon = new FakeElement("input", { name: "longitude", value: "" });

    const transport = new FakeElement("select", { name: "transport_mode" });
    transport.options = [
        { value: "driving", text: "Car" },
        { value: "transit", text: "Subway / Bus" },
    ];
    transport.selectedIndex = 0;
    transport.value = "driving";

    const rideCheck = new FakeElement("input", {
        type: "checkbox",
        name: "requires_transport",
    });
    const driversContainer = new FakeElement("div", {
        "data-progressive-drivers": "",
        hidden: "",
    });
    const dropoff = new FakeElement("select", { name: "dropoff_driver" });
    dropoff.options = [
        { value: "", text: "Not assigned" },
        { value: "1", text: "alex_user" },
    ];
    dropoff.selectedIndex = 0;
    dropoff.value = "";
    const pickup = new FakeElement("select", { name: "pickup_driver" });
    pickup.options = [
        { value: "", text: "Not assigned" },
        { value: "1", text: "alex_user" },
    ];
    pickup.selectedIndex = 0;
    pickup.value = "";
    driversContainer.append(dropoff, pickup);

    const locDetails = new FakeElement("div", {
        "data-progressive-location-details": "",
    });
    locDetails.append(transport, rideCheck, driversContainer);

    const tentative = new FakeElement("input", {
        type: "checkbox",
        name: "is_tentative",
    });

    const review = new FakeElement("section", {
        id: "event-review",
        class: "review",
        "data-event-review": "",
        "data-timezone": "America/New_York",
        "data-is-edit": "false",
    });
    const reviewPrompt = new FakeElement("p", { "data-review-prompt": "" });
    reviewPrompt.textContent = "Looks right? Add it, or change anything above.";
    const reviewTitle = new FakeElement("b", { "data-review-title": "" });
    reviewTitle.textContent = "Picnic";
    const reviewWhen = new FakeElement("small", { "data-review-when": "" });
    reviewWhen.textContent =
        "Saturday 5 December, 10:00 AM to 12:00 PM (America/New_York)";
    const reviewParticipants = new FakeElement("small", {
        "data-review-participants": "",
    });
    reviewParticipants.textContent = "Whole family";
    const reviewWhere = new FakeElement("small", { "data-review-where": "" });
    reviewWhere.textContent = "Central Park, car";
    const reviewDrivers = new FakeElement("small", {
        "data-review-drivers": "",
    });
    reviewDrivers.textContent = "No transportation requested";
    const reviewStatus = new FakeElement("small", {
        "data-review-status-label": "",
    });
    reviewStatus.textContent = "Confirmed";
    const reviewTravel = new FakeElement("div", { "data-review-travel": "" });
    const travelStale = new FakeElement("p", {
        "data-review-travel-stale": "",
        hidden: "",
    });
    const travelList = new FakeElement("div", {
        "data-review-travel-list": "",
    });
    reviewTravel.append(travelStale, travelList);
    review.append(
        reviewPrompt,
        reviewTitle,
        reviewWhen,
        reviewParticipants,
        reviewWhere,
        reviewDrivers,
        reviewStatus,
        reviewTravel
    );
    const kinds = new FakeElement("fieldset", { "data-place-pick": "" });
    const radios = ["in_person", "virtual", "hybrid", "home", "none"].map((kind) => {
        const label = new FakeElement("label");
        if (!["in_person", "hybrid"].includes(kind)) {
            label.setAttribute("data-clears", "the place");
        }
        const radio = new FakeElement("input", { name: "location_type", value: kind });
        label.append(radio);
        kinds.append(label);
        return radio;
    });
    radios[0].checked = true;
    const notice = new FakeElement("p", { "data-clear-notice": "", hidden: "" });
    const allowClear = new FakeElement("input", { "data-allow-clear": "" });
    kinds.append(notice, allowClear);
    const place = new FakeElement("div", { "data-place-section": "" });
    const meeting = new FakeElement("div", { "data-meeting-section": "" });
    const platform = new FakeElement("input", { name: "meeting_platform" });
    const meetingUrl = new FakeElement("input", { name: "meeting_url" });
    meeting.append(platform, meetingUrl);
    place.append(location);

    const reviewNotice = new FakeElement("p", { "data-review-notice": "" });

    form.append(
        title,
        date,
        timesContainer,
        tzInput,
        whoPick,
        kinds,
        place,
        meeting,
        lat,
        lon,
        locDetails,
        tentative,
        review,
        reviewNotice
    );

    const doc = new FakeElement("html", { "data-clock": "12" });
    doc.documentElement = doc;
    doc.readyState = "complete";
    doc.body = new FakeElement("body");
    doc.body.append(form);
    doc.documentElement.append(doc.body);
    doc.createElement = (tag) => new FakeElement(tag);
    doc.addEventListener = FakeElement.prototype.addEventListener.bind(doc);

    const windowListeners = new Map();
    const win = {
        addEventListener(type, fn) {
            if (!windowListeners.has(type)) windowListeners.set(type, []);
            windowListeners.get(type).push(fn);
        },
        dispatchWindowEvent(type) {
            for (const fn of windowListeners.get(type) || []) fn();
        },
    };

    class FakeMutationObserver {
        constructor(cb) {
            this.cb = cb;
        }
        observe() {}
    }

    vm.runInNewContext(script, {
        document: doc,
        window: win,
        Event: class {
            constructor(type, opts = {}) {
                this.type = type;
                this.bubbles = Boolean(opts.bubbles);
            }
        },
        MutationObserver: FakeMutationObserver,
    });

    return {
        doc,
        win,
        form,
        endTimeError,
        radios,
        notice,
        allowClear,
        place,
        meeting,
        platform,
        locDetails,
        title,
        date,
        startTime,
        endTime,
        endDate,
        toggleEndDate,
        p1Check,
        p2Check,
        location,
        transport,
        rideCheck,
        dropoff,
        pickup,
        tentative,
        review,
        reviewTitle,
        reviewWhen,
        reviewParticipants,
        reviewWhere,
        reviewDrivers,
        reviewStatus,
        travelStale,
        travelList,
    };
}

test("changing end_time and individual fields immediately updates the review panel", () => {
    const dom = buildFormDom();

    // Bug #191 exact scenario: change end_time to 12:30 without clicking Check details again
    dom.endTime.value = "12:30";
    dom.endTime.dispatchEvent({ type: "input", bubbles: true });
    dom.endTime.dispatchEvent({ type: "change", bubbles: true });
    assert.match(dom.reviewWhen.textContent, /12:30 PM/);
    assert.doesNotMatch(dom.reviewWhen.textContent, /12:00 PM/);

    // Title change
    dom.title.value = "Family Brunch";
    dom.title.dispatchEvent({ type: "input", bubbles: true });
    assert.equal(dom.reviewTitle.textContent, "Family Brunch");

    // Date change
    dom.date.value = "2026-12-06";
    dom.date.dispatchEvent({ type: "change", bubbles: true });
    assert.match(dom.reviewWhen.textContent, /Sunday 6 December/);

    // Location + transport change
    dom.location.value = "Prospect Park";
    dom.transport.selectedIndex = 1;
    dom.transport.value = "transit";
    dom.transport.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.reviewWhere.textContent, "Prospect Park, subway / bus");

    // Participants change
    dom.p2Check.checked = true;
    dom.p2Check.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.reviewParticipants.textContent, "Kid5");

    // Drivers change
    dom.rideCheck.checked = true;
    dom.rideCheck.dispatchEvent({ type: "change", bubbles: true });
    dom.dropoff.selectedIndex = 1;
    dom.dropoff.value = "1";
    dom.dropoff.dispatchEvent({ type: "change", bubbles: true });
    assert.match(dom.reviewDrivers.textContent, /Drop-off: Alex/);

    // Tentative status change
    dom.tentative.checked = true;
    dom.tentative.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.reviewStatus.textContent, "Not confirmed yet");

    // Travel checks marked stale when schedule/place/participants changed
    assert.equal(dom.travelStale.hidden, false);
    assert.equal(dom.travelList.hidden, true);
});

test("consecutive changes and pageshow restoration keep latest values", () => {
    const dom = buildFormDom();

    dom.endTime.value = "12:30";
    dom.endTime.dispatchEvent({ type: "change", bubbles: true });
    dom.endTime.value = "13:15";
    dom.endTime.dispatchEvent({ type: "change", bubbles: true });
    dom.startTime.value = "11:15";
    dom.startTime.dispatchEvent({ type: "change", bubbles: true });

    assert.match(dom.reviewWhen.textContent, /11:15 AM to 1:15 PM/);

    // Simulate bfcache / reopening restore where form inputs differ from initial HTML
    dom.title.value = "Restored Title";
    dom.win.dispatchWindowEvent("pageshow");
    assert.equal(dom.reviewTitle.textContent, "Restored Title");
    assert.match(dom.reviewWhen.textContent, /11:15 AM to 1:15 PM/);

    // Reverting title back to original updates title too
    dom.title.value = "Picnic";
    dom.title.dispatchEvent({ type: "input", bubbles: true });
    assert.equal(dom.reviewTitle.textContent, "Picnic");
});

test("end_date toggle, clearing location, and incomplete time never keep stale values", () => {
    const dom = buildFormDom();

    // Multi-day via end_date toggle
    dom.toggleEndDate.checked = true;
    dom.toggleEndDate.dispatchEvent({ type: "change", bubbles: true });
    dom.endDate.value = "2026-12-06";
    dom.endDate.dispatchEvent({ type: "change", bubbles: true });
    assert.match(dom.reviewWhen.textContent, /Sun 6 Dec, 12:00 PM/);

    // Unchecking end_date clears endDate and removes end-date prefix
    dom.toggleEndDate.checked = false;
    dom.toggleEndDate.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.endDate.value, "");
    assert.doesNotMatch(dom.reviewWhen.textContent, /Sun 6 Dec/);

    // Incomplete time clears old 12:00 PM rather than keeping stale time
    dom.endTime.value = "";
    dom.endTime.dispatchEvent({ type: "input", bubbles: true });
    assert.doesNotMatch(dom.reviewWhen.textContent, /12:00 PM/);
    assert.match(dom.reviewWhen.textContent, /end time not set/);

    // Completing time shows new time
    dom.endTime.value = "12:45";
    dom.endTime.dispatchEvent({ type: "input", bubbles: true });
    assert.match(dom.reviewWhen.textContent, /12:45 PM/);

    // A ride stays on, and in view, when the place is cleared: nothing is dropped
    // unseen. Turning it off resets the drivers.
    dom.rideCheck.checked = true;
    dom.rideCheck.dispatchEvent({ type: "change", bubbles: true });
    dom.dropoff.selectedIndex = 1;
    dom.dropoff.value = "1";
    dom.dropoff.dispatchEvent({ type: "change", bubbles: true });
    assert.match(dom.reviewDrivers.textContent, /Drop-off: Alex/);

    dom.location.value = "";
    dom.location.dispatchEvent({ type: "input", bubbles: true });
    assert.equal(dom.reviewWhere.textContent, "No place set, car");
    assert.match(dom.reviewDrivers.textContent, /Drop-off: Alex/);
    dom.rideCheck.checked = false;
    dom.rideCheck.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.reviewDrivers.textContent, "No transportation requested");
    assert.equal(dom.dropoff.value, "");
});

test("the kind of event decides which fields show, and says what saving removes", () => {
    const dom = buildFormDom();
    const form = dom.form;
    const pick = (kind) => {
        dom.radios.forEach((radio) => {
            radio.checked = radio.getAttribute("value") === kind;
        });
        dom.radios
            .find((radio) => radio.checked)
            .dispatchEvent({ type: "change", bubbles: true });
    };
    const { place, meeting, notice, allowClear, locDetails } = dom;
    assert.ok(form);
    assert.equal(place.hidden, false);
    assert.equal(meeting.hidden, true);
    assert.equal(notice.hidden, true);

    pick("virtual");
    assert.equal(place.hidden, true);
    assert.equal(meeting.hidden, false);
    assert.equal(locDetails.hidden, true);
    assert.equal(notice.textContent, "Saving this change removes the place.");
    assert.equal(allowClear.value, "on");
    assert.equal(dom.reviewWhere.textContent, "Online");
    dom.platform.value = "Zoom";
    dom.platform.dispatchEvent({ type: "input", bubbles: true });
    assert.equal(dom.reviewWhere.textContent, "Zoom");

    for (const kind of ["home", "none"]) {
        pick(kind);
        assert.equal(place.hidden && meeting.hidden && locDetails.hidden, true);
    }
    assert.equal(dom.reviewWhere.textContent, "No place set");

    // Back again: the typed place was only hidden, never lost.
    pick("hybrid");
    assert.equal(place.hidden || meeting.hidden || locDetails.hidden, false);
    assert.match(dom.reviewWhere.textContent, /^Central Park · Zoom/);
    pick("in_person");
    assert.equal(notice.hidden, true);
    assert.equal(allowClear.value, "");
});

test("an end that isn't after the start is refused until another end day is chosen", () => {
    const dom = buildFormDom();
    const set = (input, value) => {
        input.value = value;
        input.dispatchEvent({ type: "input", bubbles: true });
        input.dispatchEvent({ type: "change", bubbles: true });
    };
    const refused = () => {
        assert.equal(Boolean(dom.endTime.problem), !dom.endTimeError.hidden);
        return !dom.endTimeError.hidden;
    };
    assert.equal(refused(), false);

    set(dom.startTime, "18:00");
    set(dom.endTime, "16:00");
    assert.equal(refused(), true);
    // Never shown as ending the next day.
    assert.doesNotMatch(dom.reviewWhen.textContent, /Sun 6 Dec/);
    set(dom.endTime, "18:00");
    assert.equal(refused(), true);
    set(dom.endTime, "18:30");
    assert.equal(refused(), false);

    set(dom.endTime, "02:00");
    dom.toggleEndDate.checked = true;
    dom.toggleEndDate.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(refused(), true);
    set(dom.endDate, "2026-12-06");
    assert.equal(refused(), false);
    dom.toggleEndDate.checked = false;
    dom.toggleEndDate.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(refused(), true);
});

test("the suggested end stays inside the same day", () => {
    const dom = buildFormDom();
    dom.endTime.value = "";
    dom.startTime.value = "23:30";
    dom.startTime.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(dom.endTime.value, "23:59");
    assert.equal(dom.endTimeError.hidden, true);
});
