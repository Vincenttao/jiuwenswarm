import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import { readFileSync } from 'node:fs';
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';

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
const outfile = 'node_modules/.cache/native-contract-review/timeline.mjs';
await build({ entryPoints: ['./src/features/contractReview/ContractReviewTimeline.tsx'], bundle: true,
  packages: 'external', platform: 'node', format: 'esm', jsx: 'automatic', outfile,
  define: { 'import.meta.env': '{}' }, loader: { '.css': 'empty', '.svg': 'dataurl', '.png': 'dataurl' } });
const { ContractReviewTimeline, ContractReviewMembers } = await import(new URL(`../${outfile}`, import.meta.url));

const messageId = 'a'.repeat(32);
const digest = 'b'.repeat(64);
const planCard = { kind: 'card', entity_id: 'i1:plan:2', version: 1, sequence: 2,
  payload: { messageId, intakeId: 'i1', planId: 'p1', rev: 2 } };
const coordinator = { kind: 'member', entity_id: 'review-coordinator', version: 1, sequence: 1,
  payload: { displayName: 'Agent-Hub · 会审协调员' } };
const snapshot = { highSequence: 2, cards: [planCard], members: [coordinator], tasks: [] };
const empty = { highSequence: 0, cards: [], members: [], tasks: [] };
const plan = { planId: 'p1', rev: 2, digest, instruction: '核对第二期付款', members: [
  { specialty: 'finance', selectedExpert: 'finance-1', requiredByPolicy: true, reason: '核对已付工程款',
    evidence: [{ page: 2, quote: '进度款按核定计量支付' }] },
  { specialty: 'legal', selectedExpert: 'legal-1', requiredByPolicy: true, reason: '支付条件待核对', evidence: [] },
] };

async function mount(request, showMembers = false) {
  const container = document.body.appendChild(document.createElement('div'));
  const root = createRoot(container);
  return {
    container,
    async render(sessionId, connected = true) {
      await act(async () => root.render(createElement(I18nextProvider, { i18n },
        createElement('div', null,
          createElement(ContractReviewTimeline, { sessionId, connected, request }),
          showMembers && createElement(ContractReviewMembers, { sessionId, request })))));
    },
    async click(id) {
      const button = container.querySelector(`[data-testid="${id}"]`);
      assert.ok(button, `expected ${id}`);
      await act(async () => button.click());
    },
    async close() { await act(async () => root.unmount()); container.remove(); },
  };
}

test('reopened chat can open the coordinator plan and explicitly confirm the displayed revision', async () => {
  const calls = [];
  const view = await mount(async (method, params) => {
    calls.push([method, params]);
    if (method === 'contract_review.snapshot') return snapshot;
    if (method === 'contract_review.plan') return { messageId, status: 'plan_ready', plan };
    if (method === 'contract_review.confirm') return { messageId, runId: 'run-1', memberIds: ['m1', 'm2'], replay: false };
    assert.fail(`Unexpected method ${method}`);
  });
  try {
    await view.render('original');
    assert.deepEqual(calls, [['contract_review.snapshot', { session_id: 'original' }]]);
    assert.match(view.container.textContent, /Agent-Hub · 会审协调员/);
    assert.match(view.container.textContent, /第 2 版/);
    await view.click(`contract-review-open-${messageId}`);
    assert.match(view.container.textContent, /核对第二期付款/);
    assert.match(view.container.textContent, /核对已付工程款/);
    assert.match(view.container.textContent, /财务.*finance-1/);
    assert.match(view.container.textContent, /法务.*legal-1/);
    assert.match(view.container.textContent, /进度款按核定计量支付/);
    assert.equal(calls.length, 2);
    await view.click(`contract-review-confirm-${messageId}`);
    assert.deepEqual(calls, [
      ['contract_review.snapshot', { session_id: 'original' }],
      ['contract_review.plan', { session_id: 'original', messageId }],
      ['contract_review.confirm', { session_id: 'original', messageId, planId: 'p1', rev: 2, digest }],
    ]);
    assert.match(view.container.textContent, /run-1/);
    assert.equal(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`), null);
  } finally { await view.close(); }
});

test('switching chats discards late plan content and reconnecting rechecks access', async () => {
  let resolvePlan;
  let revoked = false;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (revoked) throw Object.assign(new Error('private error text'), { code: 'NOT_FOUND' });
      return params.session_id === 'original' ? snapshot : empty;
    }
    if (method === 'contract_review.plan') return new Promise((resolve) => { resolvePlan = resolve; });
    assert.fail(`Unexpected method ${method}`);
  });
  try {
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    await view.render('different');
    await act(async () => resolvePlan({ messageId, status: 'plan_ready', plan }));
    assert.equal(view.container.textContent, '');
    await view.render('original');
    assert.match(view.container.textContent, /Agent-Hub/);
    await view.render('original', false);
    assert.equal(view.container.textContent, '');
    revoked = true;
    await view.render('original');
    assert.equal(view.container.textContent, '');
  } finally { await view.close(); }
});

test('the original chat shows one published card per immutable report revision', async () => {
  let revoked = false;
  const assignment = { messageId, planId: 'p1', runId: 'run-1', memberId: 'legal-1',
    specialty: 'legal', expert: 'legal-v1' };
  const member = { kind: 'member', entity_id: '["run-1","legal-1"]', sequence: 3, version: 1,
    payload: assignment };
  const task = { kind: 'task', entity_id: member.entity_id, sequence: 4, version: 1,
    payload: { ...assignment, state: 'PENDING_DISPATCH' } };
  const report = { kind: 'card', entity_id: 'run-1:report:1', sequence: 5, version: 1,
    payload: { type: 'report', messageId, planId: 'p1', planRev: 2, runId: 'run-1', revision: 1, digest,
      opinion: 'sensitive content must never appear from a card reference' } };
  const amended = { ...report, entity_id: 'run-1:report:2', sequence: 6,
    payload: { ...report.payload, revision: 2, digest: 'd'.repeat(64) } };
  const forged = { ...report, entity_id: 'other-run:report:1', sequence: 7,
    payload: { ...report.payload, runId: 'other-run' } };
  const view = await mount(async (method, params) => {
    assert.equal(method, 'contract_review.snapshot');
    if (params.session_id !== 'original') return empty;
    if (revoked) throw Object.assign(new Error('private error'), { code: 'NOT_FOUND' });
    return { highSequence: 7, cards: [report, planCard, amended, report, forged],
      members: [coordinator, member], tasks: [task] };
  });
  const visible = () => [...view.container.querySelectorAll('[data-testid="contract-review-report-card"]')];
  try {
    await view.render('original');
    assert.equal(visible().length, 2);
    assert.match(visible()[0].textContent, /报告已发布.*第 1 版/);
    assert.match(visible()[1].textContent, /报告已发布.*第 2 版/);
    assert.match(visible()[0].textContent, /Agent-Hub · 会审协调员/);
    assert.doesNotMatch(view.container.textContent, /sensitive content|other-run/);
    await view.render('different');
    assert.equal(visible().length, 0);
    await view.render('original');
    assert.equal(visible().length, 2);
    await view.render('original', false);
    revoked = true;
    await view.render('original');
    assert.equal(visible().length, 0);
  } finally { await view.close(); }
});

test('report details load on explicit open and disappear after material or session access changes', async () => {
  const identity = { messageId, planId: 'p1', runId: 'run-1' };
  const experts = ['legal', 'finance'].map((specialty) => ({ ...identity, specialty, expert: specialty + '-v1',
    memberId: specialty + '-1' }));
  const members = [coordinator, ...experts.map((payload) => ({ kind: 'member',
    entity_id: JSON.stringify([identity.runId, payload.memberId]), payload }))];
  const tasks = members.slice(1).map((item) => ({ ...item, kind: 'task',
    payload: { ...item.payload, state: 'PENDING_DISPATCH' } }));
  const reportCard = { kind: 'card', entity_id: 'run-1:report:1', sequence: 8, version: 1,
    payload: { ...identity, type: 'report', planRev: 2, revision: 1, digest } };
  const report = { planId: 'p1', rev: 2, revision: 1, digest, bodyVersion: 'V1', requiresReview: true,
    instruction: '核对第二期付款', opinions: experts.map(({ memberId, expert }, index) => ({
      member: memberId, expert, attempt: 1, revision: 1, opinion: { findings: [{
        item: '付款条款', result: index ? '财务意见：需补凭证' : '法务意见：付款前核对', comment: '留存核验结论',
        basis: { materialId: 'C1', version: 'V1', page: 2, quote: '<b>计量资料核验后支付</b>' },
      }] },
    })) };
  const response = { messageId, runId: 'run-1', view: report };
  let reportCalls = 0;
  let next = async () => response;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      return params.session_id === 'original' ? { ...snapshot, highSequence: 8, cards: [planCard, reportCard], members, tasks } : empty;
    }
    assert.equal(method, 'contract_review.report');
    assert.deepEqual(params, { session_id: 'original', messageId, runId: 'run-1', revision: 1 });
    reportCalls += 1;
    return next();
  });
  const detail = () => view.container.querySelector('[data-testid="contract-review-report-detail"]');
  const open = 'contract-review-open-report-run-1:report:1';
  try {
    await view.render('original');
    assert.equal(reportCalls, 0);
    assert.doesNotMatch(view.container.textContent, /核对第二期付款/);
    await view.click(open);
    assert.equal(reportCalls, 1);
    assert.match(detail().textContent, /核对第二期付款/);
    assert.match(detail().textContent, /legal-v1.*法务意见：付款前核对/);
    assert.match(detail().textContent, /finance-v1.*财务意见：需补凭证/);
    assert.match(detail().textContent, /复核中/);
    assert.match(detail().textContent, /C1.*V1.*第 2 页/);
    assert.match(detail().textContent, /<b>计量资料核验后支付<\/b>/);
    assert.equal(detail().querySelector('b'), null);
    next = async () => { throw Object.assign(new Error('raw private error'), { code: 'NOT_FOUND' }); };
    await act(async () => new Promise((resolve) => window.setTimeout(resolve, 1900)));
    assert.match(view.container.textContent, /报告当前不可查看/);
    assert.doesNotMatch(view.container.textContent, /计量资料核验后支付|raw private error|核对第二期付款/);
    await view.render('another');
    await view.render('original');
    let delayed;
    next = () => new Promise((resolve) => { delayed = resolve; });
    await view.click(open);
    assert.equal(typeof delayed, 'function');
    await view.render('different');
    await act(async () => delayed(response));
    assert.doesNotMatch(view.container.textContent, /计量资料核验后支付/);
    await view.render('original');
    next = async () => ({ ...response, view: { ...report, revision: 2 } });
    await view.click(open);
    assert.doesNotMatch(view.container.textContent, /计量资料核验后支付/);
  } finally { await view.close(); }
});

test('the member drawer opens the accepted opinion while another expert still needs material', async () => {
  const assignments = ['legal', 'finance'].map((specialty) => ({ messageId, planId: 'p1', runId: 'run-1',
    specialty, expert: specialty + '-v1', memberId: specialty + '-1' }));
  const members = assignments.map((payload) => ({ kind: 'member',
    entity_id: JSON.stringify([payload.runId, payload.memberId]), payload }));
  const tasks = members.map((member, index) => ({ ...member, kind: 'task', payload: { ...member.payload,
    state: 'PENDING_DISPATCH', activity: { attempt: 2, operations: [], memberState: index ? 'INPUT_REQUIRED' : 'DELIVERED',
      ...(index ? {} : { opinion: { state: 'ACCEPTED', revision: 3 } }) } } }));
  const result = { messageId, runId: 'run-1', view: { member: 'legal-1', expert: 'legal-v1', attempt: 2, revision: 3,
    opinion: { findings: [{ item: '付款责任', result: '法务意见：核对计量', comment: '留存复核记录',
      basis: { materialId: 'C1', version: 'V1', page: 2, quote: '<b>已确认的付款条件</b>' } }] } } };
  let next = async () => result;
  let reads = 0;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') return params.session_id === 'original' ?
      { ...snapshot, highSequence: 6, members: [coordinator, ...members], tasks } : empty;
    assert.equal(method, 'contract_review.opinion');
    assert.deepEqual(params, { session_id: 'original', messageId, runId: 'run-1', memberId: 'legal-1', attempt: 2, revision: 3 });
    reads += 1;
    return next();
  }, true);
  const row = (member) => [...view.container.querySelectorAll('[data-testid="team-area-member-item"]')]
    .find((button) => button.dataset.variant === 'run-1:' + member);
  const detail = () => view.container.querySelector('[data-testid="contract-review-opinion-detail"]');
  try {
    await view.render('original');
    await act(async () => row('finance-1').click());
    assert.match(view.container.textContent, /待补件/);
    assert.equal(view.container.querySelector('[data-testid="contract-review-open-opinion"]'), null);
    await act(async () => row('legal-1').click());
    assert.equal(reads, 0);
    await view.click('contract-review-open-opinion');
    assert.equal(reads, 1);
    assert.match(detail().textContent, /legal-v1.*核对计量/);
    assert.match(detail().textContent, /C1.*V1.*第 2 页/);
    assert.match(detail().textContent, /<b>已确认的付款条件<\/b>/);
    assert.equal(detail().querySelector('b'), null);
    next = async () => { throw Object.assign(new Error('private refusal detail'), { code: 'NOT_FOUND' }); };
    await waitForNativeReview(() => reads > 1, 120);
    assert.doesNotMatch(view.container.textContent, /已确认的付款条件|private refusal detail/);
    await act(async () => row('finance-1').click());
    assert.equal(detail(), null);
    let delayed;
    next = () => new Promise((resolve) => { delayed = resolve; });
    await act(async () => row('legal-1').click());
    await view.click('contract-review-open-opinion');
    assert.equal(typeof delayed, 'function');
    await view.render('different');
    await act(async () => delayed(result));
    assert.doesNotMatch(view.container.textContent, /已确认的付款条件/);
    await view.render('original');
    next = async () => ({ ...result, view: { ...result.view, attempt: 3 } });
    await act(async () => row('legal-1').click());
    await view.click('contract-review-open-opinion');
    assert.doesNotMatch(view.container.textContent, /已确认的付款条件/);
  } finally { await view.close(); }
});

test('the native drawer retries only the eligible failed attempt and recovers a lost reply', async () => {
  const assignment = { messageId, planId: 'p1', runId: 'run-1', specialty: 'legal', expert: 'legal-v1', memberId: 'legal-1' };
  const member = { kind: 'member', entity_id: JSON.stringify(['run-1', 'legal-1']), payload: assignment };
  let activity = { attempt: 1, operations: [], memberState: 'DELIVERY_FAILED', retryable: false,
    opinion: { state: 'REJECTED', revision: 1, reasonCode: 'CITATION_REJECTED' } };
  const calls = [];
  let first = true;
  let refused;
  let resolveReceipt;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (params.session_id !== 'original') return empty;
      return { ...snapshot, highSequence: 4, members: [coordinator, member], tasks: [
        { ...member, kind: 'task', payload: { ...assignment, activity, state: 'PENDING_DISPATCH' } },
      ] };
    }
    assert.equal(method, 'contract_review.retry');
    calls.push(params);
    if (refused) throw Object.assign(new Error("private authority detail"), { code: refused });
    if (first) {
      first = false;
      throw new Error('private upstream response was lost');
    }
    return new Promise((resolve) => { resolveReceipt = resolve; });
  }, true);
  const row = () => [...view.container.querySelectorAll('[data-testid="team-area-member-item"]')]
    .find((button) => button.dataset.variant === 'run-1:legal-1');
  const element = (id) => view.container.querySelector(`[data-testid="${id}"]`);
  try {
    await view.render('original');
    await act(async () => row().click());
    assert.match(view.container.textContent, /引文/);
    assert.equal(element('contract-review-open-retry'), null);
    activity = { ...activity, retryable: true };
    await waitForNativeReview(() => element('contract-review-open-retry'), 125);
    await view.click('contract-review-open-retry');
    assert.equal(element('contract-review-confirm-retry').disabled, true);
    const reason = element('contract-review-retry-reason');
    await act(async () => {
      Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(reason, '复核正确的计量页');
      reason.dispatchEvent(new window.Event('input', { bubbles: true }));
    });
    await view.click('contract-review-confirm-retry');
    assert.equal(calls.length, 1);
    assert.doesNotMatch(view.container.textContent, /private upstream/);
    await view.click('contract-review-confirm-retry');
    assert.equal(element('contract-review-confirm-retry').disabled, true);
    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0], { session_id: 'original', messageId, runId: 'run-1', memberId: 'legal-1',
      attempt: 1, reason: '复核正确的计量页' });
    assert.deepEqual(calls[0], calls[1]);
    await act(async () => resolveReceipt({ messageId, runId: 'run-1', memberId: 'legal-1', priorAttempt: 1, attempt: 2 }));
    assert.match(element('contract-review-retry-receipt').textContent, /2/);
    assert.doesNotMatch(element('contract-review-retry-receipt').textContent, /已受理/);
    assert.ok(!element('contract-review-confirm-retry') || element('contract-review-confirm-retry').disabled);
    activity = { ...activity, attempt: 2 };
    await waitForNativeReview(() => element('contract-review-open-retry') && !element('contract-review-retry-receipt'), 125);
    await view.click('contract-review-open-retry');
    const nextReason = element('contract-review-retry-reason');
    await act(async () => {
      Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(nextReason, '再审新一轮');
      nextReason.dispatchEvent(new window.Event('input', { bubbles: true }));
    });
    refused = 'RUN_NOT_RETRYABLE';
    await view.click('contract-review-confirm-retry');
    assert.ok(element('contract-review-confirm-retry').disabled);
    assert.doesNotMatch(view.container.textContent, /private authority detail/);
    assert.equal(calls.at(-1).attempt, 2);
    await view.render('elsewhere');
    assert.equal(element('contract-review-retry-receipt'), null);
  } finally { await view.close(); }
});

test('native supplement selects a reply card, stages one PDF, and sends only its opaque target', async () => {
  const a = 'supplement-' + 'a'.repeat(64);
  const b = 'supplement-' + 'b'.repeat(64);
  const otherMessage = 'b'.repeat(32);
  const identities = [
    { messageId, planId: 'p1', runId: 'run-1', memberId: 'finance-1' },
    { messageId: otherMessage, planId: 'p2', runId: 'run-2', memberId: 'finance-2' },
  ];
  const assignments = identities.map((scope) => ({ ...scope, specialty: 'finance', expert: 'finance-v1' }));
  const members = assignments.map((payload) => ({ kind: 'member',
    entity_id: JSON.stringify([payload.runId, payload.memberId]), payload }));
  const tasks = members.map((member) => ({ ...member, kind: 'task', payload: { ...member.payload, state: 'PENDING_DISPATCH' } }));
  const requests = identities.map((identity, index) => ({
    kind: 'card', entity_id: index ? b : a, version: 1, sequence: index + 8,
    payload: { type: 'supplement-request', ...identity, planRev: 2, attempt: 1,
      requestId: 'request-' + index, role: 'schedule' },
  }));
  const calls = [];
  let lost = true;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (params.session_id === 'elsewhere') return empty;
      return { ...snapshot, highSequence: 9, members, tasks, cards: [
        ...requests, planCard, { ...planCard, entity_id: 'i2:plan:2',
          payload: { messageId: otherMessage, intakeId: 'i2', planId: 'p2', rev: 2 } },
      ] };
    }
    if (method === 'contract_review.upload') {
      calls.push([method, params]);
      return { fileRef: params.fileRef, offset: params.size, complete: true, filename: `review-${params.fileRef}.pdf` };
    }
    assert.equal(method, 'chat.send');
    calls.push([method, params]);
    if (lost) { lost = false; throw new Error('response lost'); }
    return { messageId: 'c'.repeat(32), status: 'accepted' };
  });
  try {
    await view.render('original');
    assert.equal(view.container.querySelectorAll('[data-testid="contract-review-supplement-card"]').length, 2);
    assert.equal(calls.length, 0);
    await view.click(`contract-review-reply-${b}`);
    const input = view.container.querySelector('[data-testid="contract-review-supplement-file"]');
    assert.ok(input);
    const file = new File(['%PDF-1.7\n补件样本'], '补件.pdf', { type: 'application/pdf' });
    Object.defineProperty(input, 'files', { value: [file] });
    await act(async () => input.dispatchEvent(new window.Event('change', { bubbles: true })));
    await view.click('contract-review-send-supplement');
    await act(async () => new Promise((done) => window.setTimeout(done, 40)));
    await view.click('contract-review-send-supplement');
    await act(async () => new Promise((done) => window.setTimeout(done, 40)));
    const sends = calls.filter(([method]) => method === 'chat.send').map(([, params]) => params);
    assert.equal(sends.length, 2);
    assert.equal(calls[0][0], 'contract_review.upload');
    assert.equal(sends[0].session_id, 'original');
    const submitted = sends[0].contract_review;
    assert.deepEqual(Object.keys(submitted).sort(), ['files', 'replyTo', 'submissionKey', 'usageDecision']);
    assert.equal(submitted.replyTo, b);
    assert.equal(submitted.usageDecision, 'attachment');
    assert.equal(submitted.files[0].role, 'schedule');
    assert.match(submitted.submissionKey, /^[a-zA-Z0-9_.-]+$/);
    assert.deepEqual(sends[0], sends[1]);
    assert.match(view.container.textContent, /补件已提交/);
    await view.render('elsewhere');
    assert.equal(view.container.querySelectorAll('[data-testid="contract-review-supplement-card"]').length, 0);
  } finally { await view.close(); }
});

for (const choice of [
  { name: 'new revision', usage: 'revision', wire: { bodyVersion: 'V2', runFrozen: true },
    label: /正文已更新至 V2.*原批次已冻结/ },
  { name: 'unchanged revision', usage: 'revision', wire: { bodyVersion: 'V1', runFrozen: false },
    label: /正文仍为 V1/ },
  { name: 'attachment', usage: 'attachment', wire: {}, label: /已确认为附件/ },
]) {
  test(`pending supplement usage ${choice.name} requires an explicit owner decision in its original chat`, async () => {
    const requestId = 'measurement-1';
    const cardId = 'supplement-' + 'a'.repeat(64);
    const decisionId = 'supplement-decision-' + 'b'.repeat(64);
    const assignment = { messageId, planId: 'p1', runId: 'run-1', memberId: 'finance-1',
      specialty: 'finance', expert: 'finance-v1' };
    const member = { kind: 'member', entity_id: '["run-1","finance-1"]', payload: assignment };
    const task = { ...member, kind: 'task', payload: { ...assignment, state: 'PENDING_DISPATCH' } };
    const ref = { messageId, planId: 'p1', planRev: 2, runId: 'run-1', memberId: 'finance-1', attempt: 1,
      requestId, role: 'schedule' };
    const requestCard = { kind: 'card', entity_id: cardId, sequence: 5, version: 1,
      payload: { type: 'supplement-request', ...ref } };
    const decisionCard = { kind: 'card', entity_id: decisionId, sequence: 6, version: 1,
      payload: { type: 'supplement-decision', ...ref, submissionId: 'submission-1', materialId: 'S1', version: 1 } };
    const commands = [];
    let pending = false;
    let decided = false;
    const view = await mount(async (method, params) => {
      if (method === 'contract_review.snapshot') {
        if (params.session_id !== 'original') return empty;
        return { ...snapshot, members: [coordinator, member], tasks: [task], highSequence: 6,
          cards: [planCard, ...(decided ? [] : [pending ? decisionCard : requestCard])] };
      }
      if (method === 'contract_review.upload') {
        return { fileRef: params.fileRef, offset: params.size, complete: true, filename: `review-${params.fileRef}.pdf` };
      }
      if (method === 'chat.send') {
        assert.equal(params.session_id, 'original');
        assert.equal(params.contract_review.replyTo, cardId);
        assert.equal(params.contract_review.usageDecision, 'pending');
        pending = true;
        return { messageId: 'e'.repeat(32), status: 'accepted' };
      }
      if (method === 'contract_review.status') {
        return { messageId: 'e'.repeat(32), status: 'supplement_received',
          supplement: { submissionId: 'submission-1', usageDecision: 'pending' } };
      }
      assert.equal(method, 'contract_review.supplement_decide');
      commands.push(params);
      assert.deepEqual(params, { session_id: 'original', messageId, cardId: decisionId,
        usageDecision: choice.usage, reason: '负责人已书面确认材料用途' });
      decided = true;
      return { messageId, cardId: decisionId, submissionId: 'submission-1', usageDecision: choice.usage,
        ...choice.wire };
    });
    try {
      await view.render('original');
      await view.click(`contract-review-reply-${cardId}`);
      const input = view.container.querySelector('[data-testid="contract-review-supplement-file"]');
      Object.defineProperty(input, 'files', { value: [new File(['%PDF-1.7\n修订资料'], '附件.pdf', { type: 'application/pdf' })] });
      await act(async () => input.dispatchEvent(new window.Event('change', { bubbles: true })));
      await view.click('contract-review-supplement-usage-pending');
      await view.click('contract-review-send-supplement');
      await act(async () => new Promise((done) => window.setTimeout(done, 2000)));
      const usage = view.container.querySelector('[data-testid="contract-review-supplement-decision-card"]');
      assert.ok(usage);
      assert.match(usage.textContent, /待负责人确认用途/);
      assert.match(usage.textContent, /S1.*第 1 版/);
      assert.equal(commands.length, 0);
      await view.click(`contract-review-decide-${choice.usage}`);
      const reason = view.container.querySelector('[data-testid="contract-review-supplement-decision-reason"]');
      const confirm = view.container.querySelector('[data-testid="contract-review-confirm-supplement-decision"]');
      assert.equal(confirm.disabled, true);
      await act(async () => {
        Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(reason, '负责人已书面确认材料用途');
        reason.dispatchEvent(new window.Event('input', { bubbles: true }));
      });
      await view.click('contract-review-confirm-supplement-decision');
      assert.equal(commands.length, 1);
      assert.match(view.container.textContent, choice.label);
      await view.render('different');
      assert.doesNotMatch(view.container.textContent, /待负责人确认用途/);
      assert.doesNotMatch(view.container.textContent, choice.label);
    } finally { await view.close(); }
  });
}

test('the native timeline resumes its ordered event subscription and clears a revoked session', async () => {
  const tag = 'a'.repeat(64);
  const otherTag = 'b'.repeat(64);
  const newer = { ...planCard, version: 3, sequence: 4,
    payload: { ...planCard.payload, rev: 3 } };
  const sameCard = { ...newer, version: 2, sequence: 5,
    payload: { ...planCard.payload, rev: 1 } };
  let readySnapshot = { ...snapshot, viewTag: tag };
  let originals = 0;
  const pending = [];
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (params.session_id !== 'original') return empty;
      originals += 1;
      return readySnapshot;
    }
    assert.equal(method, 'contract_review.events');
    assert.equal(params.session_id, 'original');
    assert.equal(params.limit, 64);
    assert.equal(params.waitMs, 1500);
    return new Promise((resolve, reject) => pending.push({ params, resolve, reject }));
  });
  async function nextRequest(index, after, expectedTag = tag) {
    for (let tries = 0; tries < 40 && !pending[index]; tries += 1) {
      await act(async () => new Promise((done) => window.setTimeout(done, 60)));
    }
    assert.ok(pending[index], `expected subscription request ${index} after ${after}`);
    assert.equal(pending[index].params.after, after);
    assert.equal(pending[index].params.viewTag, expectedTag);
    return pending[index];
  }
  const reply = (after, nextSequence, highSequence, events, options = {}) => ({
    after, nextSequence, highSequence, viewTag: tag, resetRequired: false, events, ...options,
  });
  try {
    await view.render('original');
    assert.match(view.container.textContent, /第 2 版/);
    const first = await nextRequest(0, 2);
    await act(async () => first.resolve(reply(2, 3, 4, [{ sequence: 3 }])));
    const second = await nextRequest(1, 3);
    await act(async () => second.resolve(reply(3, 4, 4, [{ sequence: 4, entity: newer }])));
    assert.match(view.container.textContent, /第 3 版/);
    assert.equal(view.container.querySelectorAll(`[data-testid="contract-review-open-${messageId}"]`).length, 1);

    const gap = await nextRequest(2, 4);
    await act(async () => gap.resolve(reply(4, 6, 6, [{ sequence: 6 }])));
    const repair = await nextRequest(3, 4);
    await act(async () => repair.resolve(reply(4, 5, 6, [{ sequence: 5, entity: sameCard }])));
    assert.match(view.container.textContent, /第 3 版/);
    assert.doesNotMatch(view.container.textContent, /第 1 版/);

    const lost = await nextRequest(4, 5);
    await view.render('original', false);
    assert.equal(view.container.textContent, '');
    readySnapshot = { ...snapshot, viewTag: otherTag, highSequence: 6, cards: [newer] };
    await act(async () => lost.resolve(reply(5, 6, 6, [{ sequence: 6, entity: { ...sameCard, sequence: 6 } }])));
    assert.equal(view.container.textContent, '');
    await view.render('original', true);
    const refreshed = await nextRequest(5, 6, otherTag);
    readySnapshot = { ...readySnapshot, viewTag: tag, highSequence: 7 };
    await act(async () => refreshed.resolve(reply(6, 6, 7, [], { resetRequired: true })));
    const revoked = await nextRequest(6, 7);
    await act(async () => revoked.reject(Object.assign(new Error('private'), { code: 'NOT_FOUND' })));
    assert.equal(view.container.textContent, '');
    assert.equal(originals, 3);
  } finally { await view.close(); }
});

test('a reset clears cached review data and retries a temporary snapshot failure', async () => {
  const previousTag = 'a'.repeat(64);
  const currentTag = 'b'.repeat(64);
  const currentCard = { ...planCard, version: 2, sequence: 3, payload: { ...planCard.payload, rev: 3 } };
  let snapshotRequests = 0;
  let resumed = false;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      snapshotRequests += 1;
      if (snapshotRequests === 1) return { ...snapshot, viewTag: previousTag };
      if (snapshotRequests === 2) throw new Error('temporary snapshot failure');
      return { ...snapshot, highSequence: 3, viewTag: currentTag, cards: [currentCard] };
    }
    assert.equal(method, 'contract_review.events');
    if (params.viewTag === currentTag) {
      assert.equal(params.after, 3);
      resumed = true;
      return new Promise(() => {});
    }
    return { after: 2, nextSequence: 2, highSequence: 3, viewTag: currentTag, resetRequired: true, events: [] };
  });
  try {
    await view.render('original');
    await waitForNativeReview(() => snapshotRequests === 2);
    assert.equal(view.container.textContent, '', 'discard the old view while current auth cannot be confirmed');
    await waitForNativeReview(() => resumed, 160);
    assert.match(view.container.textContent, /第 3 版/);
    assert.equal(snapshotRequests, 3);
  } finally { await view.close(); }
});

test('a delayed command snapshot cannot undo a newer event in the same view', async () => {
  const tag = 'a'.repeat(64);
  const tagged = { ...snapshot, viewTag: tag };
  const newer = { ...planCard, version: 2, sequence: 3, payload: { ...planCard.payload, rev: 3 } };
  let sendEvent;
  let sendSnapshot;
  let snapshots = 0;
  const submitted = 'd'.repeat(32);
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (++snapshots === 1) return tagged;
      return new Promise((resolve) => { sendSnapshot = resolve; });
    }
    if (method === 'contract_review.status') return { messageId: submitted, status: 'plan_ready' };
    assert.equal(method, 'contract_review.events');
    if (params.after === 3) return new Promise(() => {});
    assert.equal(params.after, 2);
    return new Promise((resolve) => { sendEvent = resolve; });
  });
  try {
    await view.render('original');
    await waitForNativeReview(() => sendEvent);
    await act(async () => window.dispatchEvent(new window.CustomEvent('contract-review-submitted', {
      detail: { sessionId: 'original', messageId: submitted },
    })));
    await waitForNativeReview(() => sendSnapshot);
    await act(async () => sendEvent({
      after: 2, nextSequence: 3, highSequence: 3, viewTag: tag, resetRequired: false,
      events: [{ sequence: 3, entity: newer }],
    }));
    assert.match(view.container.textContent, /第 3 版/);
    await act(async () => sendSnapshot(tagged));
    assert.match(view.container.textContent, /第 3 版/);
    assert.equal(snapshots, 2);
  } finally { await view.close(); }
});

test('a snapshot requested before invalidation cannot reveal the old view', async () => {
  const previousTag = 'a'.repeat(64);
  const currentTag = 'b'.repeat(64);
  const tagged = { ...snapshot, viewTag: previousTag };
  const newer = { ...planCard, version: 2, sequence: 3, payload: { ...planCard.payload, rev: 3 } };
  let sendReset;
  const snapshots = [];
  let fresh = true;
  const submitted = 'd'.repeat(32);
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') {
      if (fresh) { fresh = false; return tagged; }
      return new Promise((resolve) => snapshots.push(resolve));
    }
    if (method === 'contract_review.status') return { messageId: submitted, status: 'plan_ready' };
    assert.equal(method, 'contract_review.events');
    if (params.viewTag === currentTag) return new Promise(() => {});
    return new Promise((resolve) => { sendReset = resolve; });
  });
  try {
    await view.render('original');
    await waitForNativeReview(() => sendReset);
    await act(async () => window.dispatchEvent(new window.CustomEvent('contract-review-submitted', {
      detail: { sessionId: 'original', messageId: submitted },
    })));
    await waitForNativeReview(() => snapshots.length === 1);
    await act(async () => sendReset({
      after: 2, nextSequence: 2, highSequence: 3, viewTag: currentTag, resetRequired: true, events: [],
    }));
    assert.equal(view.container.textContent, '');
    await act(async () => snapshots[0](tagged));
    assert.equal(view.container.textContent, '');
    await waitForNativeReview(() => snapshots.length === 2);
    await act(async () => snapshots[1]({ ...tagged, highSequence: 3, viewTag: currentTag, cards: [newer] }));
    assert.match(view.container.textContent, /第 3 版/);
  } finally { await view.close(); }
});

test('the timeline is mounted inside the ordinary native chat panel', () => {
  const chatPanel = readFileSync('src/components/ChatPanel/index.tsx', 'utf8');
  assert.match(chatPanel, /<ContractReviewTimeline\b/);
});

test('an authoritative revision conflict removes the stale confirm action and redacts details', async () => {
  const view = await mount(async (method) => {
    if (method === 'contract_review.snapshot') return snapshot;
    if (method === 'contract_review.plan') return { messageId, status: 'plan_ready', plan };
    if (method === 'contract_review.confirm') throw Object.assign(new Error('private detail'), { code: 'REVISION_CONFLICT' });
    assert.fail(`Unexpected method ${method}`);
  });
  try {
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    await view.click(`contract-review-confirm-${messageId}`);
    assert.match(view.container.textContent, /方案已变更/);
    assert.doesNotMatch(view.container.textContent, /private detail/);
    assert.equal(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`), null);
  } finally { await view.close(); }
});

async function waitForNativeReview(condition, attempts = 100) {
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (condition()) return;
    await act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
  }
  assert.ok(condition(), 'native review status was not reflected in the timeline');
}

test('a review accepted in the open composer progresses to its plan without a reload', async () => {
  window.localStorage.clear();
  const calls = [];
  let ready = false;
  const view = await mount(async (method, params) => {
    calls.push([method, params]);
    if (method === 'contract_review.snapshot') return ready ? snapshot : empty;
    if (method === 'contract_review.status') {
      return ready ? { messageId, status: 'plan_ready', plan } : { messageId, status: 'pending' };
    }
    assert.fail(`Unexpected method ${method}`);
  });
  const announce = async (sessionId) => act(async () => window.dispatchEvent(new dom.window.CustomEvent('contract-review-submitted', {
    detail: { sessionId, messageId },
  })));
  try {
    await view.render('original');
    await announce('another');
    assert.equal(calls.length, 1);
    await announce('original');
    assert.match(view.container.textContent, /拟定会审方案/);
    ready = true;
    await waitForNativeReview(() => view.container.querySelector(`[data-testid="contract-review-open-${messageId}"]`));
    assert.doesNotMatch(view.container.textContent, /拟定会审方案/);
    assert.ok(calls.some(([method, params]) => method === 'contract_review.status' && params.messageId === messageId
      && params.session_id === 'original'));
  } finally { await view.close(); }
});

test('reload restores recent receipt IDs and shows the scanned PDF page when intake fails', async () => {
  window.localStorage.clear();
  window.localStorage.setItem('workswarm.contractReview.pending:original', JSON.stringify([messageId]));
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') return empty;
    assert.equal(method, 'contract_review.status');
    assert.deepEqual(params, { session_id: 'original', messageId });
    return { messageId, status: 'failed', error: { code: 'PDF_PAGE_NO_TEXT', page: 3, detail: 'private path' } };
  });
  try {
    await view.render('original');
    assert.match(view.container.textContent, /第 3 页/);
    assert.doesNotMatch(view.container.textContent, /private path/);
  } finally { await view.close(); window.localStorage.clear(); }
});

test('notes an unassigned recommended specialty and prevents sending an incomplete plan', async () => {
  const incomplete = { ...plan, members: [...plan.members,
    { specialty: 'cost', selectedExpert: null, requiredByPolicy: false, reason: null, evidence: [] }] };
  const calls = [];
  const view = await mount(async (method) => {
    calls.push(method);
    if (method === 'contract_review.snapshot') return snapshot;
    if (method === 'contract_review.plan') return { messageId, status: 'plan_ready', plan: incomplete };
    assert.fail(`Unexpected method ${method}`);
  });
  try {
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    assert.match(view.container.textContent, /造价.*未选定/);
    assert.ok(view.container.querySelector('[data-testid="contract-review-blocked"]'));
    assert.equal(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`), null);
    assert.deepEqual(calls, ['contract_review.snapshot', 'contract_review.plan']);
  } finally { await view.close(); }
});

test('native edits use eligible candidates and the shown revision and survive reopening', async () => {
  const updatedDigest = 'e'.repeat(64);
  const legal = { ...plan.members[1], candidates: [
    { id: 'legal-1', eligible: true }, { id: 'legal-2', eligible: true }, { id: 'blocked', eligible: false },
  ] };
  let current = { ...plan, members: [plan.members[0], legal] };
  const calls = [];
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') return snapshot;
    if (method === 'contract_review.plan') return { messageId, status: 'plan_ready', plan: current };
    calls.push([method, params]);
    if (method === 'contract_review.revise') {
      current = { ...current, rev: 3, digest: updatedDigest,
        members: [plan.members[0], { ...legal, selectedExpert: 'legal-2', reason: params.reason }] };
      return { messageId, status: 'plan_ready', plan: current };
    }
    if (method === 'contract_review.confirm') {
      current = { ...current, runId: 'run-3' };
      return { messageId, runId: 'run-3', memberIds: ['m1', 'm2'] };
    }
    assert.fail(`Unexpected method ${method}`);
  });
  try {
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    await view.click('contract-review-choose-legal');
    const select = view.container.querySelector('[data-testid="contract-review-edit-expert"]');
    assert.deepEqual([...select.options].map((option) => option.value).filter(Boolean), ['legal-1', 'legal-2']);
    assert.equal(view.container.querySelector('[data-testid="contract-review-remove-legal"]'), null);
    const save = view.container.querySelector('[data-testid="contract-review-edit-save"]');
    assert.equal(save.disabled, true);
    const reason = view.container.querySelector('[data-testid="contract-review-edit-reason"]');
    await act(async () => {
      select.value = 'legal-2';
      select.dispatchEvent(new window.Event('change', { bubbles: true }));
      const setText = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
      setText.call(reason, '补充桥梁施工合同经验');
      reason.dispatchEvent(new window.Event('input', { bubbles: true }));
    });
    await view.click('contract-review-edit-save');
    assert.deepEqual(calls, [['contract_review.revise', { session_id: 'original', messageId,
      planId: 'p1', rev: 2, action: 'choose', specialty: 'legal', expert: 'legal-2', reason: '补充桥梁施工合同经验' }]]);
    assert.match(view.container.textContent, /第 3 版/);
    assert.match(view.container.textContent, /法务.*legal-2/);
    await view.render('original', false);
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    assert.match(view.container.textContent, /第 3 版/);
    await view.click(`contract-review-confirm-${messageId}`);
    assert.deepEqual(calls[1], ['contract_review.confirm', { session_id: 'original', messageId,
      planId: 'p1', rev: 3, digest: updatedDigest }]);
    await view.render('original', false);
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    assert.match(view.container.textContent, /run-3/);
    assert.equal(view.container.querySelector('[data-testid="contract-review-choose-legal"]'), null);
    assert.equal(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`), null);
  } finally { await view.close(); }
});

test('pending clause decisions use explicit inclusion or omission', async () => {
  const undecided = {
    ...plan,
    members: [...plan.members, { specialty: 'structure', selectedExpert: 'structure-1',
      requiredByPolicy: false, candidates: [{ id: 'structure-1', eligible: true }], evidence: [] }],
    assessment: { needsConfirmation: ['structure', 'cost'],
      evidence: [{ specialty: 'cost', page: 4, quote: '工程量计价范围有待核对' }] },
    additions: [],
  };
  const calls = [];
  let current = undecided;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') return snapshot;
    if (method === 'contract_review.plan') return { messageId, status: 'plan_ready', plan: current };
    assert.equal(method, 'contract_review.revise');
    calls.push(params);
    current = { ...current, rev: current.rev + 1, digest: 'f'.repeat(64), assessment: {
      ...current.assessment,
      needsConfirmation: current.assessment.needsConfirmation.filter((specialty) => specialty !== params.specialty),
    } };
    return { messageId, status: 'plan_ready', plan: current };
  });
  async function enterReason(text) {
    const reason = view.container.querySelector('[data-testid="contract-review-edit-reason"]');
    const setText = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
    await act(async () => {
      setText.call(reason, text);
      reason.dispatchEvent(new window.Event('input', { bubbles: true }));
    });
  }
  try {
    await view.render('original');
    await view.click(`contract-review-open-${messageId}`);
    assert.match(view.container.textContent, /工程量计价范围有待核对/);
    assert.equal(view.container.querySelector('[data-testid="contract-review-choose-structure"]'), null);
    await view.click('contract-review-add-structure');
    await enterReason('需要核对结构计算依据');
    await view.click('contract-review-edit-save');
    assert.deepEqual(calls[0], { session_id: 'original', messageId, planId: 'p1', rev: 2,
      action: 'add', specialty: 'structure', expert: 'structure-1', reason: '需要核对结构计算依据' });
    await view.click('contract-review-remove-cost');
    await enterReason('本次付款争议已有财务负责');
    await view.click('contract-review-edit-save');
    assert.deepEqual(calls[1], { session_id: 'original', messageId, planId: 'p1', rev: 3,
      action: 'remove', specialty: 'cost', reason: '本次付款争议已有财务负责' });
    assert.ok(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`));
  } finally { await view.close(); }
});

test('the native member area opens the correct expert when two batches use the same specialty', async () => {
  assert.equal(typeof ContractReviewMembers, 'function');
  const secondId = 'c'.repeat(32);
  const batches = [
    { runId: 'run-12', memberId: 'member-12', messageId, planId: 'p1', specialty: 'legal', expert: 'legal-1' },
    { runId: 'run-23', memberId: 'member-23', messageId: secondId, planId: 'p2', specialty: 'legal', expert: 'legal-1' },
  ];
  const secondCard = { ...planCard, entity_id: 'i2:plan:2', sequence: 3,
    payload: { messageId: secondId, intakeId: 'i2', planId: 'p2', rev: 2 } };
  const recovered = {
    highSequence: 7,
    cards: [planCard, secondCard],
    members: [coordinator, ...batches.map((payload, index) => ({
      kind: 'member', entity_id: JSON.stringify([payload.runId, payload.memberId]), version: 1, sequence: 4 + index, payload,
    }))],
    tasks: batches.map((payload, index) => ({
      kind: 'task', entity_id: JSON.stringify([payload.runId, payload.memberId]), version: 1, sequence: 6 + index,
      payload: { ...payload, state: 'PENDING_DISPATCH' },
    })),
  };
  let ready = false;
  let denied = false;
  let activity;
  const view = await mount(async (method, params) => {
    assert.equal(method, 'contract_review.snapshot');
    if (params.session_id !== 'original') return empty;
    if (denied) throw Object.assign(new Error('private denial detail'), { code: 'FORBIDDEN' });
    if (!ready) return snapshot;
    return { ...recovered, tasks: recovered.tasks.map((task) => (
      task.payload.memberId === 'member-23' && activity
        ? { ...task, payload: { ...task.payload, activity } }
        : task
    )) };
  }, true);
  try {
    await view.render('original');
    const memberArea = view.container.querySelector('[data-testid="contract-review-members"]');
    assert.ok(memberArea);
    const row = (memberId) => [...memberArea.querySelectorAll('[data-testid="team-area-member-item"]')]
      .find((button) => button.dataset.variant === memberId);
    const first = 'run-12:member-12';
    const second = 'run-23:member-23';
    assert.ok(row('review-coordinator'));
    assert.equal(row(first), undefined);
    ready = true;
    await waitForNativeReview(() => row(first), 240);
    assert.ok(row(first));
    assert.ok(row(second));
    await act(async () => row(second).click());
    const detail = memberArea.querySelector('[data-testid="contract-review-member-detail"]');
    assert.match(detail.textContent, /run-23/);
    assert.match(detail.textContent, /待派单/);
    assert.doesNotMatch(detail.textContent, /run-12/);
    activity = {
      memberId: 'member-23',
      attempt: 1,
      memberState: 'DELIVERY_FAILED',
      operations: [
        { operationKey: 'admit-23', action: 'admit', attempt: 1, state: 'ACCEPTED', taskId: 'remote-task-23' },
        { operationKey: 'resume-23', action: 'resume', attempt: 1, state: 'PENDING_VERIFICATION' },
        { operationKey: 'other-attempt', action: 'resume', attempt: 2, state: 'ACCEPTED', taskId: 'wrong-attempt-task' },
        { operationKey: 'unproven-admit', action: 'admit', attempt: 1, state: 'ACCEPTED' },
      ],
      opinion: { state: 'REJECTED', revision: 1, reasonCode: 'CITATION_REJECTED' },
    };
    await waitForNativeReview(() => detail.textContent.includes('remote-task-23'), 240);
    assert.match(detail.textContent, /已受理/);
    assert.match(detail.textContent, /待核实/);
    assert.match(detail.textContent, /resume-23/);
    assert.doesNotMatch(detail.textContent, /unproven-admit/);
    assert.match(detail.textContent, /拒收/);
    assert.match(detail.textContent, /意见第 1 版/);
    assert.match(detail.textContent, /交付失败/);
    assert.match(detail.textContent, /引文|CITATION_REJECTED/);
    assert.doesNotMatch(detail.textContent, /验收通过/);
    activity = { ...activity, memberState: 'DELIVERED', opinion: { state: 'ACCEPTED', revision: 1 } };
    await waitForNativeReview(() => detail.textContent.includes('验收通过'), 240);
    assert.doesNotMatch(detail.textContent, /拒收/);
    assert.doesNotMatch(detail.textContent, /wrong-attempt-task|run-12/);
    await act(async () => row('review-coordinator').click());
    assert.match(detail.textContent, /Agent-Hub/);
    assert.match(detail.textContent, /run-23/);
    assert.match(detail.textContent, /run-12/);
    assert.match(detail.textContent, /remote-task-23/);
    denied = true;
    await waitForNativeReview(() => !view.container.querySelector('[data-testid="contract-review-members"]'), 240);
    assert.doesNotMatch(view.container.textContent, /private denial detail|member-23/);
    await view.render('other');
    denied = false;
    assert.equal(view.container.querySelector('[data-testid="contract-review-members"]'), null);
    await view.render('original');
    assert.equal(view.container.querySelector('[data-testid="contract-review-member-detail"]'), null);
    await view.render('original', false);
    assert.equal(view.container.querySelector('[data-testid="contract-review-members"]'), null);
  } finally { await view.close(); }
});

test('the native ToolPanel exposes the contract review roster for an ordinary chat', () => {
  const panel = readFileSync('src/components/ToolPanel/index.tsx', 'utf8');
  const app = readFileSync('src/App.tsx', 'utf8');
  assert.match(panel, /<ContractReviewMembers\s+sessionId=\{resolvedSessionId\}/);
  assert.match(app, /useContractReviewRoster\(sessionId\)/);
});

test('opens the native execution graph, navigates expert attempts, and refreshes redacted step evidence', async () => {
  const binding = { messageId, planId: 'p1', runId: 'run-1', memberId: 'legal-1', specialty: 'legal', expert: 'legal' };
  const tasks = [{ kind: 'task', entity_id: '["run-1","legal-1"]', sequence: 4, version: 1,
    payload: { ...binding, state: 'PENDING_DISPATCH' } }];
  const members = [...snapshot.members, { kind: 'member', entity_id: '["run-1","legal-1"]', sequence: 3, version: 1,
    payload: binding }];
  const calls = [];
  let redacted = false;
  let evidenceRevoked = false;
  let resolveSecondPage;
  const view = await mount(async (method, params) => {
    if (method === 'contract_review.snapshot') return { ...snapshot, highSequence: 4, members, tasks };
    calls.push([method, params]);
    let result;
    switch (method) {
      case 'contract_review.graph':
        result = { planId: 'p1', rev: 2, bodyVersion: 'V1', nodes: [
          { id: 'C1', kind: 'contract', label: '合同', bodyVersion: 'V1' },
          { id: 'legal-1', kind: 'member', label: '法务专家', specialty: 'legal', expert: 'legal', state: 'IN_REVIEW', activeAttempt: 2, reason: '核对支付条件' },
          { id: 'run-1:report', kind: 'report', label: '报告', outstandingMemberIds: ['legal-1'] },
        ], edges: [{ from: 'C1', to: 'legal-1' }, { from: 'legal-1', to: 'run-1:report' }] };
        break;
      case 'contract_review.attempts':
        result = { activeAttempt: 2, attempts: [{ attempt: 1, syncState: 'CURRENT' }, { attempt: 2, syncState: 'PENDING' }] };
        break;
      case 'contract_review.steps':
        result = { sourceHighSeq: 1, contiguousSeq: 1, finalSeq: 1, syncState: 'CURRENT',
          lastSyncedAt: '2026-12-04T00:00:00Z', nextCursor: 1, hasMore: false,
          events: [{ seq: 1, stepId: 'read', kind: 'tool', phase: 'END', toolName: `读取第 ${params.attempt} 次合同` }] };
        break;
      case 'contract_review.step':
        result = redacted ? { seq: 1, kind: 'tool', redacted: true } : {
          seq: 1, stepId: 'read', kind: 'tool', phase: 'END', toolName: '读取原页', inputRefs: ['C1@V1:1', 'C1@V1:p2', 'C1@V1'],
          occurredAt: '2026-12-04T00:00:00Z', safeError: '示例安全摘要',
        };
        break;
      case 'contract_review.evidence':
        if (evidenceRevoked) throw Object.assign(new Error('不可展示的存储路径'), { code: 'NOT_FOUND' });
        if (params.ref === 'C1@V1:p2') {
          return new Promise((resolve) => { resolveSecondPage = resolve; });
        }
        result = { materialId: 'C1', version: 1, page: 1, text: '引用中的支付条款原文' };
        break;
      default:
        assert.fail(`unexpected request ${method}`);
    }
    return { messageId, runId: 'run-1', view: result };
  }, true);
  try {
    await view.render('original');
    const row = [...view.container.querySelectorAll('[data-testid="team-area-member-item"]')]
      .find((button) => button.dataset.variant === 'run-1:legal-1');
    assert.ok(row);
    await act(async () => row.click());
    await view.click('contract-review-open-graph-run-1');
    const graph = view.container.querySelector('[data-testid="contract-review-graph"]');
    assert.ok(graph);
    assert.match(graph.textContent, /合同/);
    assert.match(graph.textContent, /报告/);
    assert.match(graph.textContent, /核对支付条件/);
    assert.deepEqual(calls[0], ['contract_review.graph', { session_id: 'original', messageId, runId: 'run-1' }]);
    await view.click('contract-review-graph-member-legal-1');
    const scope = { session_id: 'original', messageId, runId: 'run-1', memberId: 'legal-1' };
    assert.ok(calls.some(([name, value]) => name === 'contract_review.attempts' && value.memberId === scope.memberId));
    const attempt = view.container.querySelector('[data-testid="contract-review-trace-attempt"]');
    assert.equal(attempt.value, '2');
    await act(async () => {
      attempt.value = '1';
      attempt.dispatchEvent(new window.Event('change', { bubbles: true }));
    });
    assert.ok(calls.some(([name, value]) => name === 'contract_review.steps' && value.attempt === 1));
    await view.click('contract-review-trace-step-1');
    const detail = () => view.container.querySelector('[data-testid="contract-review-trace-detail"]');
    assert.match(detail().textContent, /C1@V1:1/);
    assert.match(detail().textContent, /2026/);
    assert.match(detail().textContent, /示例安全摘要/);
    assert.deepEqual(calls.at(-1), ['contract_review.step', { ...scope, attempt: 1, seq: 1 }]);
    assert.equal(view.container.querySelector('[data-testid="contract-review-open-evidence-C1@V1"]'), null);
    await view.click('contract-review-open-evidence-C1@V1:1');
    const evidence = () => view.container.querySelector('[data-testid="contract-review-evidence-page"]');
    assert.match(evidence().textContent, /引用中的支付条款原文/);
    assert.match(evidence().textContent, /第 1 页/);
    assert.match(evidence().textContent, /C1/);
    assert.deepEqual(calls.at(-1), ['contract_review.evidence', { ...scope, attempt: 1, seq: 1, ref: 'C1@V1:1' }]);
    await view.click('contract-review-open-evidence-C1@V1:p2');
    assert.equal(typeof resolveSecondPage, 'function');
    await view.click('contract-review-open-evidence-C1@V1:1');
    await act(async () => resolveSecondPage({ messageId, runId: 'run-1', view: {
      materialId: 'C1', version: 1, page: 2, text: '晚到的第二页原文',
    } }));
    assert.match(evidence().textContent, /引用中的支付条款原文/);
    assert.doesNotMatch(evidence().textContent, /晚到的第二页原文/);
    evidenceRevoked = true;
    await waitForNativeReview(() => !evidence()?.textContent.includes('引用中的支付条款原文'), 240);
    assert.match(view.container.textContent, /原页当前不可查看/);
    assert.doesNotMatch(view.container.textContent, /不可展示的存储路径/);
    redacted = true;
    await view.click('contract-review-trace-step-1');
    assert.doesNotMatch(detail().textContent, /C1@V1:1|读取原页|示例安全摘要/);
    assert.match(detail().textContent, /隐藏|权限/);
    await view.render('another', false);
    assert.equal(view.container.querySelector('[data-testid="contract-review-graph"]'), null);
    assert.equal(detail(), null);
    assert.equal(evidence(), null);
  } finally { await view.close(); }
});

for (const [code, reason] of [
  ['SELECTION_STALE', /目录或审查策略已更新/],
  ['EXPERT_GRANT_REVOKED', /专家授权已撤销/],
]) {
  test(`a blocked ${code} selection refreshes in the same chat and requires explicit confirmation`, async () => {
    const updates = [];
    const next = { ...plan, rev: 3, digest: 'c'.repeat(64), catalogVersion: 'catalog-2',
      additions: [{ specialty: 'cost', candidates: [{ id: 'cost-2', eligible: true }] }],
      members: [plan.members[0], { ...plan.members[1], selectedExpert: 'legal-2' }] };
    const view = await mount(async (method, params) => {
      if (method === 'contract_review.snapshot') return snapshot;
      if (method === 'contract_review.plan') return {
        messageId, status: 'plan_ready', plan: { ...plan, catalogVersion: 'catalog-1',
          additions: [{ specialty: 'cost', candidates: [{ id: 'cost-1', eligible: true }] }] },
      };
      updates.push([method, params]);
      if (method === 'contract_review.refresh') return { messageId, status: 'plan_ready', plan: next };
      assert.equal(method, 'contract_review.confirm');
      if (params.rev === 2) throw Object.assign(new Error('private upstream detail'),
        { code, status: code === 'SELECTION_STALE' ? 409 : 403 });
      return { messageId, runId: 'run-new' };
    });
    try {
      await view.render('original');
      await view.click(`contract-review-open-${messageId}`);
      await view.click(`contract-review-confirm-${messageId}`);
      assert.match(view.container.textContent, reason);
      assert.doesNotMatch(view.container.textContent, /private upstream detail/);
      assert.equal(view.container.querySelector(`[data-testid="contract-review-confirm-${messageId}"]`), null);
      await view.click(`contract-review-refresh-${messageId}`);
      assert.deepEqual(updates, [
        ['contract_review.confirm', { session_id: 'original', messageId, planId: 'p1', rev: 2, digest }],
        ['contract_review.refresh', { session_id: 'original', messageId, planId: 'p1', rev: 2 }],
      ]);
      const changes = view.container.querySelector('[data-testid="contract-review-selection-changes"]');
      assert.ok(changes);
      assert.match(changes.textContent, /legal-1.*legal-2/);
      assert.match(changes.textContent, /catalog-1.*catalog-2/);
      assert.match(changes.textContent, /cost-1/);
      assert.match(changes.textContent, /cost-2/);
      assert.doesNotMatch(view.container.textContent, /run-new/);
      await view.click(`contract-review-confirm-${messageId}`);
      assert.deepEqual(updates[2],
        ['contract_review.confirm', { session_id: 'original', messageId, planId: 'p1', rev: 3, digest: next.digest }]);
      assert.match(view.container.textContent, /run-new/);
    } finally { await view.close(); }
  });
}

for (const decision of ['adopt', 'restore', 'revoked', 'revised']) {
  test(`the pending owner reviews both native opinions and explicitly records ${decision}`, async () => {
    const assignment = { messageId, planId: 'p1', runId: 'run-1', memberId: 'legal-1',
      specialty: 'legal', expert: 'legal-v1' };
    const member = { kind: 'member', sequence: 3, version: 1, entity_id: JSON.stringify(['run-1', 'legal-1']), payload: assignment };
    const task = { ...member, kind: 'task', sequence: 4, payload: { ...assignment, state: 'PENDING_DISPATCH', activity: {
      attempt: 2, operations: [], memberState: 'PENDING_REVIEW', opinion: { state: 'PENDING_REVIEW', revision: 1 },
    } } };
    const read = { session_id: 'original', messageId, runId: 'run-1', memberId: 'legal-1', attempt: 2 };
    const basis = { materialId: 'C1', version: 'V1', page: 2, quote: '核定计量后支付' };
    const artifact = (result) => ({ member: 'legal-1', expert: 'legal-v1', attempt: 2, revision: 1,
      opinion: { findings: [{ item: '付款条件', result, basis }] } });
    const conflictDigest = 'c'.repeat(64);
    const decisions = [];
    let revoked = false;
    let revised = false;
    const view = await mount(async (method, params) => {
      if (method === 'contract_review.snapshot') return params.session_id === 'original'
        ? { ...snapshot, highSequence: 5, members: [coordinator, member], tasks: [task] } : empty;
      if (method === 'contract_review.opinion_conflicts') {
        assert.deepEqual(params, read);
        if (revoked) throw Object.assign(new Error('private grant detail'), { code: 'NOT_FOUND' });
        if (revised) {
          return { messageId, runId: 'run-1', view: { runId: 'run-1', memberId: 'legal-1', attempt: 2,
            currentRevision: 2, accepted: { ...artifact('另一位负责人已复核'), revision: 2 },
            conflicts: [{ ...artifact('须先核对第二期付款附件'), digest: conflictDigest }] } };
        }
        return { messageId, runId: 'run-1', view: { runId: 'run-1', memberId: 'legal-1', attempt: 2,
          currentRevision: 1, accepted: artifact('保留计量条件'),
          conflicts: [{ ...artifact('须先核对第二期付款附件'), digest: conflictDigest }] } };
      }
      assert.equal(method, 'contract_review.resolve_opinion');
      decisions.push(params);
      return { messageId, runId: 'run-1', memberId: 'legal-1', attempt: 2, digest: conflictDigest,
        decision, expectedRevision: 1, revision: decision === 'adopt' ? 2 : 1 };
    }, true);
    const element = (id) => view.container.querySelector(`[data-testid="${id}"]`);
    try {
      await view.render('original');
      const row = [...view.container.querySelectorAll('[data-testid="team-area-member-item"]')]
        .find((button) => button.dataset.variant === 'run-1:legal-1');
      await act(async () => row.click());
      await view.click('contract-review-open-conflicts');
      assert.match(element('contract-review-conflicts').textContent, /保留计量条件.*须先核对第二期付款附件/);
      assert.equal(decisions.length, 0);
      if (decision === 'revoked') {
        revoked = true;
        await waitForNativeReview(() => !view.container.textContent.includes('须先核对第二期付款附件'), 160);
        assert.doesNotMatch(view.container.textContent, /private grant detail|保留计量条件/);
        assert.equal(element('contract-review-confirm-resolution'), null);
        return;
      }
      await view.click(`contract-review-conflict-${decision === 'revised' ? 'adopt' : decision}`);
      assert.equal(element('contract-review-confirm-resolution').disabled, true);
      const reason = element('contract-review-resolution-reason');
      await act(async () => {
        Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(reason, '附件补充了复核依据');
        reason.dispatchEvent(new window.Event('input', { bubbles: true }));
      });
      if (decision === 'revised') {
        revised = true;
        await waitForNativeReview(() => element('contract-review-conflicts-notice')?.dataset.variant === 'stale', 160);
        assert.equal(element('contract-review-confirm-resolution'), null);
        assert.equal(decisions.length, 0);
        return;
      }
      await view.click('contract-review-confirm-resolution');
      assert.deepEqual(decisions, [{ ...read, expectedRevision: 1, digest: conflictDigest,
        decision, reason: '附件补充了复核依据' }]);
      assert.match(element('contract-review-resolution-receipt').textContent, decision === 'adopt' ? /2/ : /1/);
      await view.render('another');
      assert.doesNotMatch(view.container.textContent, /第二期付款附件|附件补充了复核依据/);
    } finally { await view.close(); }
  });
}
