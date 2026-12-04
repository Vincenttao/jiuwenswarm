import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

test('development WebSocket logging keeps review instructions and PDF bytes out of its HTTP log', () => {
  const path = new URL('../src/services/webClient.ts', import.meta.url);
  const source = ts.createSourceFile(path.pathname, readFileSync(path, 'utf8'), ts.ScriptTarget.Latest, true);
  const fn = source.statements.find((statement) => ts.isFunctionDeclaration(statement)
    && statement.name?.getText(source) === 'logDevWsTraffic');
  assert.ok(fn);
  const { outputText } = ts.transpileModule(fn.getText(source).replace('import.meta.env.DEV', 'true'),
    { compilerOptions: { target: ts.ScriptTarget.ES2022 } });
  const logs = [];
  const log = new Function('fetch', `${outputText}\nreturn logDevWsTraffic;`)((url, request) => {
    assert.equal(url, '/__dev/ws-log');
    logs.push(JSON.parse(request.body));
    return Promise.resolve();
  });
  const send = (method, params) => log({ direction: 'outgoing', messageType: 'req',
    data: { type: 'req', id: 'r1', method, params } });
  send('contract_review.upload', { data: 'private-pdf-base64', fileRef: 'name-reference' });
  send('chat.send', { content: 'private-review-focus', contract_review: { files: [] } });
  send('chat.send', { content: 'routine chat' });
  assert.deepEqual(logs.slice(0, 2).map((item) => item.data), [
    { type: 'req', id: 'r1', method: 'contract_review.upload' },
    { type: 'req', id: 'r1', method: 'chat.send' },
  ]);
  assert.equal(logs[2].data.params.content, 'routine chat');
});
