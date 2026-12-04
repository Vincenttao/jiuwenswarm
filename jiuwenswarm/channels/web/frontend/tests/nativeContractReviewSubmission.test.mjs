import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';
import ts from 'typescript';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
for (const [key, value] of Object.entries({ window: dom.window, document: dom.window.document,
  HTMLElement: dom.window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true })) {
  Object.defineProperty(globalThis, key, { value, configurable: true });
}
after(() => dom.window.close());
const { act, createElement } = await import('react');
const { createRoot } = await import('react-dom/client');
const { createInstance } = await import('i18next');
const { I18nextProvider } = await import('react-i18next');
const i18n = createInstance();
await i18n.init({ lng: 'zh', resources: { zh: { translation: JSON.parse(readFileSync('src/i18n/locales/zh.json')) } } });
const outfile = 'node_modules/.cache/native-contract-review/submission.mjs';
await build({ entryPoints: ['./src/features/contractReview/NativeReviewSubmission.tsx'], bundle: true,
  packages: 'external', platform: 'node', format: 'esm', jsx: 'automatic', outfile, loader: { '.css': 'empty' } });
const { NativeReviewSubmission } = await import(new URL(`../${outfile}`, import.meta.url));

const messageId = 'a'.repeat(32);
const contract = new File(['%PDF-1.7\nconstruction agreement'], '合同.pdf', { type: 'application/pdf' });
const estimate = new File(['%PDF-1.7\napproved estimate'], '计量.pdf', { type: 'application/pdf' });
const instruction = '核查第二期付款，排除重复计量';
const hash = (bytes) => createHash('sha256').update(bytes).digest('hex');

async function mount(options) {
  const container = document.body.appendChild(document.createElement('div'));
  const root = createRoot(container);
  await act(async () => root.render(createElement(I18nextProvider, { i18n }, createElement(NativeReviewSubmission, options))));
  const byId = (id) => {
    const element = container.querySelector(`[data-testid="${id}"]`);
    assert.ok(element, id);
    return element;
  };
  return {
    container,
    byId,
    async click(id) { await act(async () => byId(id).click()); },
    async upload(files) {
      const input = byId('contract-review-file-input');
      Object.defineProperty(input, 'files', { value: files, configurable: true });
      await act(async () => input.dispatchEvent(new dom.window.Event('change', { bubbles: true })));
    },
    async role(index, value) {
      const select = byId(`contract-review-file-role-${index}`);
      await act(async () => {
        select.value = value;
        select.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
      });
    },
    async close() { await act(async () => root.unmount()); container.remove(); },
  };
}

function staged(params) {
  const bytes = Buffer.from(params.data, 'base64');
  const offset = params.offset + bytes.length;
  const complete = offset === params.size;
  return { fileRef: params.fileRef, offset, complete,
    ...(complete ? { filename: `review-${params.fileRef}.pdf` } : {}) };
}

async function waitFor(read) {
  for (let i = 0; i < 80; i++) {
    if (read()) return;
    await act(async () => new Promise((resolve) => setTimeout(resolve, 5)));
  }
  assert.ok(read(), 'operation timed out');
}

test('the composer uploads chosen PDFs and atomically submits their roles with original chat text', async () => {
  window.localStorage.clear();
  const calls = [];
  const accepted = [];
  const view = await mount({ sessionId: 'new', getInstruction: () => instruction, ordinaryAttachments: false,
    ensureSession: async () => 'bridge-chat', onAccepted: (...values) => accepted.push(values),
    request: async (method, params) => {
      calls.push([method, params]);
      assert.equal(params.session_id, 'bridge-chat');
      if (method === 'contract_review.upload') return staged(params);
      if (method === 'chat.send') return { messageId, status: 'accepted' };
      assert.fail(`Unexpected ${method}`);
    } });
  try {
    await view.click('contract-review-submit-toggle');
    assert.match(view.byId('contract-review-pick-files').textContent, /选择会审 PDF/);
    assert.equal(view.byId('contract-review-file-input').hidden, true);
    await view.upload([contract, estimate]);
    await view.click('contract-review-submit');
    assert.equal(calls.length, 0, 'ambiguous material roles must stop submission');
    await view.role(0, 'contract');
    await view.role(1, 'bill-of-quantities');
    await view.click('contract-review-submit');
    await waitFor(() => accepted.length > 0);
    assert.deepEqual(calls.map(([method]) => method), ['contract_review.upload', 'contract_review.upload', 'chat.send']);
    const payload = calls[2][1];
    assert.equal(payload.content, instruction);
    assert.deepEqual(Object.keys(payload).sort(), ['content', 'contract_review', 'session_id']);
    const uploadedFiles = await Promise.all([contract, estimate].map(async (file) => hash(Buffer.from(await file.arrayBuffer()))));
    assert.deepEqual(payload.contract_review.files, uploadedFiles.map((fileRef, index) => ({
      fileRef, filename: `review-${fileRef}.pdf`, role: index ? 'bill-of-quantities' : 'contract',
    })));
    assert.match(payload.contract_review.submissionKey, /^[\w.-]{16,128}$/);
    assert.deepEqual(accepted, [['bridge-chat', messageId, instruction]]);
  } finally { await view.close(); }
});

test('a lost acknowledgement survives remount and retries the same source message without staging again', async () => {
  window.localStorage.clear();
  const sends = [];
  const accepted = [];
  let uploads = 0;
  const options = { sessionId: 'bridge-chat', getInstruction: () => instruction, ordinaryAttachments: false,
    ensureSession: async () => 'bridge-chat', onAccepted: (...values) => accepted.push(values),
    request: async (method, params) => {
      if (method === 'contract_review.upload') { uploads++; return staged(params); }
      assert.equal(method, 'chat.send');
      sends.push(params);
      if (sends.length === 1) throw Object.assign(new Error('private timeout detail'), { code: 'REQUEST_TIMEOUT' });
      return { messageId, status: 'duplicate' };
    } };
  let view = await mount(options);
  try {
    await view.click('contract-review-submit-toggle');
    await view.upload([contract]);
    await view.click('contract-review-submit');
    await waitFor(() => sends.length === 1 && view.container.querySelector('[role="alert"]'));
    assert.doesNotMatch(view.container.textContent, /private timeout detail/);
  } finally { await view.close(); }
  assert.ok(Object.keys(window.localStorage).length > 0);
  assert.doesNotMatch(JSON.stringify(window.localStorage), /核查第二期付款|construction agreement|合同\.pdf/);
  view = await mount(options);
  try {
    await view.click('contract-review-submit-toggle');
    await view.upload([contract]);
    await view.click('contract-review-submit');
    await waitFor(() => accepted.length > 0);
    assert.equal(uploads, 1);
    assert.deepEqual(sends[0], sends[1]);
    assert.deepEqual(accepted, [['bridge-chat', messageId, instruction]]);
    assert.equal(window.localStorage.length, 0);
  } finally { await view.close(); }
});

test('the ordinary input mounts the explicit review action while retaining the normal send control', () => {
  const inputArea = readFileSync('src/components/ChatPanel/InputArea.tsx', 'utf8');
  assert.match(inputArea, /<NativeReviewSubmission\b/);
  assert.match(inputArea, /data-testid="chat-panel-input-send"/);
  assert.match(inputArea, /getInstruction=\{extractRichContent\}/);
});


test('a valid receipt creates one source-chat bubble and is discoverable after a reload', () => {
  window.localStorage.clear();
  const path = 'src/components/ChatPanel/InputArea.tsx';
  const source = ts.createSourceFile(path, readFileSync(path, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let callback;
  function visit(node) {
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(source) === 'NativeReviewSubmission') {
      const prop = node.attributes.properties.find((item) => ts.isJsxAttribute(item) && item.name.getText(source) === 'onAccepted');
      callback = prop?.initializer?.expression?.getText(source);
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  assert.ok(callback);
  const { outputText } = ts.transpileModule(`const accept = ${callback};`, { compilerOptions: { target: ts.ScriptTarget.ES2022 } });
  const messages = [];
  const chat = { activeSessionId: 'different', getRuntime: () => ({ messages }),
    addMessage(sessionId, message) { assert.equal(sessionId, 'bridge-chat'); messages.push(message); } };
  const bindings = { useChatStore: { getState: () => chat }, useSessionStore: { getState: () => ({ getRuntime: () => ({}) }) },
    EMPTY_SKILLS: [], inputRef: { current: null }, activeSessionId: 'bridge-chat', NEW_CONVERSATION_ID: 'new' };
  const accept = new Function(...Object.keys(bindings), `${outputText}\nreturn accept;`)(...Object.values(bindings));
  try {
    accept('bridge-chat', messageId, instruction);
    accept('bridge-chat', messageId, instruction);
    assert.deepEqual(JSON.parse(window.localStorage.getItem('workswarm.contractReview.pending:bridge-chat')), [messageId]);
    assert.equal(window.localStorage.getItem('workswarm.contractReview.pending:different'), null);
    assert.doesNotMatch(JSON.stringify(window.localStorage), /核查第二期付款/);
    assert.equal(messages.length, 1);
    assert.equal(messages[0].id, messageId);
    assert.equal(messages[0].role, 'user');
    assert.equal(messages[0].content, instruction);
  } finally { window.localStorage.clear(); }
});

test('a large document is sent as bounded ordered chunks before any chat message', async () => {
  window.localStorage.clear();
  const pdf = new File(['%PDF-1.7\n', new Uint8Array(1100000)], '长合同.pdf', { type: 'application/pdf' });
  const chunks = [];
  let accepted = false;
  const view = await mount({ sessionId: 'bridge-chat', getInstruction: () => instruction, ordinaryAttachments: false,
    ensureSession: async () => 'bridge-chat', onAccepted: () => { accepted = true; },
    request: async (method, params) => {
      if (method === 'contract_review.upload') {
        const bytes = Buffer.from(params.data, 'base64');
        assert.ok(bytes.length <= 512 * 1024);
        assert.equal(params.offset, chunks.reduce((total, next) => total + next.length, 0));
        chunks.push(bytes);
        return staged(params);
      }
      assert.equal(method, 'chat.send');
      assert.equal(chunks.length, 3);
      assert.equal(params.contract_review.files[0].fileRef, hash(Buffer.concat(chunks)));
      return { messageId, status: 'accepted' };
    } });
  try {
    await view.click('contract-review-submit-toggle');
    await view.upload([pdf]);
    await view.click('contract-review-submit');
    await waitFor(() => accepted);
    assert.deepEqual(Buffer.concat(chunks), Buffer.from(await pdf.arrayBuffer()));
  } finally { await view.close(); }
});
