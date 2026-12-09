const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../static/chat/chat_home.js"), "utf8"
);

function element() {
    return {
        children: [],
        dataset: {},
        append(...children) { this.children.push(...children); },
        appendChild(child) { this.append(child); },
        querySelectorAll() { return []; },
        setAttribute() {},
        addEventListener(type, callback) { this[type] = callback; },
        focus() {},
    };
}

function setupChat() {
    const elements = {
        "chat-workspace-id": {textContent: '"household"'},
        "chat-user-id": {textContent: "1"},
        "chat-members": {textContent: "{}"},
        "chat-messages": element(),
        "chat-form": element(),
        "chat-status": element(),
        "chat-input": element(),
        "chat-priority": element(),
        "chat-send": element(),
        "chat-error": element(),
    };
    let socket;
    vm.runInNewContext(script, {
        document: {
            getElementById: id => elements[id] ?? null,
            createElement: element,
        },
        window: {addEventListener() {}},
        location: {protocol: "http:", host: "localhost"},
        WebSocket: class {
            static OPEN = 1;
            constructor() { socket = this; this.readyState = 1; this.frames = []; }
            send(frame) { this.frames.push(JSON.parse(frame)); }
        },
    });

    return { elements, socket };
}

test("live messages use the same priority badge as history", () => {
    const { elements, socket } = setupChat();
    for (const [id, priority] of ["high", "normal", undefined].entries()) {
        socket.onmessage({data: JSON.stringify({
            type: "chat_message",
            id: id + 1,
            sender_id: 2,
            sender: "child",
            created_at: "2026-11-11T12:00:00Z",
            content: "Pickup update",
            priority,
        })});

        const message = elements["chat-messages"].children.at(-1);
        const [meta, bubble] = message.children[1].children;
        const badges = meta.children.filter(child => child.className === "msg-priority");
        assert.deepEqual(
            badges.map(badge => badge.textContent),
            priority === "high" ? ["Urgent"] : [],
            `badge for priority ${priority}`
        );
        assert.equal(bubble.textContent, "Pickup update");
    }
});

function sendAndEcho({changeDraft = false, reject = false} = {}) {
    const { elements, socket } = setupChat();
    const input = elements["chat-input"];
    const priority = elements["chat-priority"];
    const form = elements["chat-form"];
    const accented = "Cafe\u0301 tomorrow?";
    input.value = accented;
    priority.checked = true;
    form.submit({preventDefault() {}});
    form.submit({preventDefault() {}});
    assert.equal(socket.frames.length, 1, "only one send may be awaiting acknowledgement");
    const [sent] = socket.frames;
    const echo = {
        type: "chat_message", id: 19, sender_id: 1, sender: "parent",
        content: accented.normalize("NFC"), created_at: "2026-11-11T12:00:00Z",
    };
    socket.onmessage({data: JSON.stringify(echo)});
    assert.equal(input.value, accented, "same-account message from another tab");
    if (changeDraft) input.value = "New draft";
    socket.onmessage({data: JSON.stringify(reject ? {type: "error", message: "Try again"} :
        {...echo, id: 20, request_id: sent.request_id})});
    return {input, priority, form, socket};
}

test("a successful send clears a decomposed accent only on its own acknowledgement", () => {
    const {input, priority} = sendAndEcho();
    assert.equal(input.value, "");
    assert.equal(priority.checked, false);
});

test("a successful send preserves a newer draft", () => {
    const {input, priority} = sendAndEcho({changeDraft: true});
    assert.equal(input.value, "New draft");
    assert.equal(priority.checked, true);
});

test("a failed send keeps the draft and allows a retry", () => {
    const {input, priority, form, socket} = sendAndEcho({reject: true});
    assert.equal(input.value, "Cafe\u0301 tomorrow?");
    assert.equal(priority.checked, true);
    form.submit({preventDefault() {}});
    assert.equal(socket.frames.length, 2);
});
