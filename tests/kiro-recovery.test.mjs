import assert from 'node:assert/strict';
import { test } from 'node:test';
import { KiroApiService } from '../src/providers/claude/claude-kiro.js';

const originalStreamApiReal = KiroApiService.prototype.streamApiReal;

function makeService(extra = {}) {
    const svc = new KiroApiService({
        MODEL_PROVIDER: 'claude-kiro-oauth',
        KIRO_OAUTH_CREDS_FILE_PATH: '/tmp/kiro-recovery-test-creds.json',
        KIRO_EMPTY_RESPONSE_MAX_RETRIES: 1,
        KIRO_EMPTY_RESPONSE_RETRY_DELAY_MS: 1,
        KIRO_STREAM_RECOVERY_MAX_RETRIES: 1,
        KIRO_STREAM_RECOVERY_RETRY_DELAY_MS: 1,
        REQUEST_MAX_RETRIES: 1,
        REQUEST_BASE_DELAY: 1,
        ...extra,
    });
    svc.isInitialized = true;
    svc.accessToken = 'test-token';
    svc._prepareAccessTokenForRequest = async () => {};
    return svc;
}

async function collect(gen) {
    const events = [];
    for await (const event of gen) events.push(event);
    return events;
}

function summarize(events) {
    const text = events
        .filter(e => e.type === 'content_block_delta' && e.delta?.type === 'text_delta')
        .map(e => e.delta.text)
        .join('');
    const thinking = events
        .filter(e => e.type === 'content_block_delta' && e.delta?.type === 'thinking_delta')
        .map(e => e.delta.thinking)
        .join('');
    const stopReason = events.find(e => e.type === 'message_delta')?.delta?.stop_reason;
    return { text, thinking, stopReason };
}

const simpleRequest = (extra = {}) => ({
    messages: [{ role: 'user', content: 'hi' }],
    max_tokens: 64,
    ...extra,
});

function encodeHeader(name, value) {
    const nameBuf = Buffer.from(name, 'utf8');
    const valueBuf = Buffer.from(value, 'utf8');
    const head = Buffer.alloc(1 + nameBuf.length + 1 + 2);
    head.writeUInt8(nameBuf.length, 0);
    nameBuf.copy(head, 1);
    head.writeUInt8(7, 1 + nameBuf.length);
    head.writeUInt16BE(valueBuf.length, 1 + nameBuf.length + 1);
    return Buffer.concat([head, valueBuf]);
}

function makeEventStreamFrame(eventType, bodyObj) {
    const body = Buffer.from(JSON.stringify(bodyObj));
    const headers = Buffer.concat([
        encodeHeader(':message-type', 'event'),
        encodeHeader(':event-type', eventType),
        encodeHeader(':content-type', 'application/json'),
    ]);
    const total = 12 + headers.length + body.length + 4;
    const prelude = Buffer.alloc(12);
    prelude.writeUInt32BE(total, 0);
    prelude.writeUInt32BE(headers.length, 4);
    return Buffer.concat([prelude, headers, body, Buffer.alloc(4)]);
}

function makeTimeoutError(label = 'idle') {
    return Object.assign(new Error(`[Kiro] ${label} timeout`), {
        kiroStreamTimeout: true,
        kiroStreamTerminal: false,
        responseFailureCode: 'KIRO_STREAM_IDLE_TIMEOUT',
        isRetryableUpstreamResponseFailure: true,
    });
}

test('stream retries once on a truly empty response and succeeds', async () => {
    const svc = makeService();
    let calls = 0;
    const script = [
        [{ type: 'stopReason', stopReason: 'END_TURN' }],
        [
            { type: 'content', content: '你好' },
            { type: 'stopReason', stopReason: 'END_TURN' },
            { type: 'tokenUsage', tokenUsage: { outputTokens: 2 } },
        ],
    ];
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        for (const event of script.shift() || []) yield event;
    };
    try {
        const events = await collect(svc.generateContentStream('claude-opus-5.5', simpleRequest()));
        assert.equal(calls, 2);
        assert.equal(summarize(events).text, '你好');
        assert.equal(summarize(events).stopReason, 'end_turn');
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('stream throws EMPTY_RESPONSE after empty retry budget is exhausted', async () => {
    const svc = makeService();
    let calls = 0;
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    try {
        await assert.rejects(
            () => collect(svc.generateContentStream('claude-opus-5.5', simpleRequest())),
            (error) => error.responseFailureCode === 'EMPTY_RESPONSE' && error.isEmptyUpstreamResponse === true,
        );
        assert.equal(calls, 2);
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('stream treats thinking-only response as non-empty and does not retry', async () => {
    const svc = makeService();
    let calls = 0;
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        yield { type: 'reasoning', reasoning: '只有思考' };
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    try {
        const events = await collect(svc.generateContentStream(
            'claude-opus-5.5',
            simpleRequest({ thinking: { type: 'enabled', budget_tokens: 1024 } }),
        ));
        assert.equal(calls, 1);
        const summary = summarize(events);
        assert.equal(summary.text, '');
        assert.equal(summary.thinking, '只有思考');
        assert.equal(summary.stopReason, 'end_turn');
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('stream does not merge buffered whitespace from one attempt into the next', async () => {
    const svc = makeService();
    let calls = 0;
    svc.streamApiReal = async function* () {
        calls++;
        yield { type: 'content', content: calls === 1 ? '   ' : 'unexpected retry' };
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    const events = [];
    await assert.rejects(async () => {
        for await (const event of svc.generateContentStream('claude-opus-5.5', simpleRequest())) {
            events.push(event);
        }
    }, { responseFailureCode: 'EMPTY_RESPONSE' });
    assert.equal(calls, 1);
    assert.deepEqual(events, [], 'the public stream must discard uncommitted whitespace on failure');
});

test('stream finishes without retrying or emitting suppressed native reasoning', async () => {
    const svc = makeService({ KIRO_EMIT_REASONING: false });
    let calls = 0;
    svc.streamApiReal = async function* () {
        calls++;
        yield { type: 'reasoning', reasoning: 'hidden thinking' };
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    const events = await collect(svc.generateContentStream('claude-opus-5.5', simpleRequest()));
    assert.equal(calls, 1);
    assert.deepEqual(summarize(events), { text: '', thinking: '', stopReason: 'end_turn' });
    assert.ok(events.some(event => event.type === 'message_stop'));
    assert.ok(!events.some(event => event.type === 'content_block_start'));
});

test('stream recovers from an idle timeout when nothing was emitted yet', async () => {
    const svc = makeService();
    let calls = 0;
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        if (calls === 1) throw makeTimeoutError();
        yield { type: 'content', content: '恢复成功' };
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    try {
        const events = await collect(svc.generateContentStream('claude-opus-5.5', simpleRequest()));
        assert.equal(calls, 2);
        assert.equal(summarize(events).text, '恢复成功');
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('stream does not retry mid-stream failure after thinking was emitted', async () => {
    const svc = makeService();
    let calls = 0;
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        yield { type: 'reasoning', reasoning: '已输出的思考' };
        throw makeTimeoutError();
    };
    try {
        await assert.rejects(
            () => collect(svc.generateContentStream(
                'claude-opus-5.5',
                simpleRequest({ thinking: { type: 'enabled', budget_tokens: 1024 } }),
            )),
            (error) => error.kiroStreamTimeout === true,
        );
        assert.equal(calls, 1);
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('stream recovers from a transient EventStream exception before content', async () => {
    const svc = makeService();
    let calls = 0;
    const transientError = Object.assign(
        new Error('[Kiro EventStream Exception] internalServerException: boom'),
        { kiroExceptionType: 'internalServerException', kiroTransientStreamError: true },
    );
    KiroApiService.prototype.streamApiReal = async function* () {
        calls++;
        if (calls === 1) throw transientError;
        yield { type: 'content', content: '重试后正文' };
        yield { type: 'stopReason', stopReason: 'END_TURN' };
    };
    try {
        const events = await collect(svc.generateContentStream('claude-opus-5.5', simpleRequest()));
        assert.equal(calls, 2);
        assert.equal(summarize(events).text, '重试后正文');
    } finally {
        KiroApiService.prototype.streamApiReal = originalStreamApiReal;
    }
});

test('unary generateContent retries once on empty response and succeeds', async () => {
    const svc = makeService();
    let callApiCalls = 0;
    svc.callApi = async () => { callApiCalls++; return { raw: true }; };
    svc._processApiResponse = () => {
        if (callApiCalls === 1) {
            return { responseText: '', reasoningText: '', sawReasoning: false, stopReason: 'end_turn', toolCalls: [], tokenUsage: null };
        }
        return { responseText: '你好', reasoningText: '', sawReasoning: false, stopReason: 'end_turn', toolCalls: [], tokenUsage: null };
    };
    const message = await svc.generateContent('claude-opus-5.5', simpleRequest());
    assert.equal(callApiCalls, 2);
    assert.deepEqual(message.content, [{ type: 'text', text: '你好' }]);
});

test('unary generateContent does not retry thinking-only response', async () => {
    const svc = makeService();
    let callApiCalls = 0;
    svc.callApi = async () => { callApiCalls++; return { raw: true }; };
    svc._processApiResponse = () => ({
        responseText: '',
        reasoningText: '只有思考',
        sawReasoning: true,
        stopReason: 'end_turn',
        toolCalls: [],
        tokenUsage: null,
    });
    const message = await svc.generateContent(
        'claude-opus-5.5',
        simpleRequest({ thinking: { type: 'enabled', budget_tokens: 1024 } }),
    );
    assert.equal(callApiCalls, 1);
    assert.equal(message.stop_reason, 'end_turn');
    assert.deepEqual(message.content, [{ type: 'thinking', thinking: '只有思考' }]);
});

test('stream idle watchdog aborts stalled stream with idle timeout', async () => {
    const svc = makeService({
        KIRO_STREAM_IDLE_SOFT_TIMEOUT_MS: 10,
        KIRO_STREAM_IDLE_HARD_TIMEOUT_MS: 30,
        KIRO_STREAM_TOTAL_TIMEOUT_MS: 1000,
    });
    svc.buildCodewhispererRequest = async () => ({ profileArn: 'arn:aws:codeWhisperer:test', _kiroToolNameMaps: null });
    svc._buildCommonAmzHeaders = () => ({});
    svc._applySidecar = () => {};
    const stalledStream = {
        [Symbol.asyncIterator]() {
            return { next: () => new Promise(() => {}) };
        },
        destroy() {},
    };
    svc._requestWithBuilderEndpointRouting = async () => ({ data: stalledStream });

    await assert.rejects(
        () => collect(svc.streamApiReal('', 'claude-opus-5.5', simpleRequest())),
        (error) => error.kiroStreamTimeout === true
            && error.kiroStreamTerminal === false
            && error.responseFailureCode === 'KIRO_STREAM_IDLE_TIMEOUT',
    );
});

test('generateContentStream recovers from idle timeout and returns content from retry', async () => {
    let requestCalls = 0;
    const svc = makeService({
        KIRO_STREAM_IDLE_SOFT_TIMEOUT_MS: 10,
        KIRO_STREAM_IDLE_HARD_TIMEOUT_MS: 30,
        KIRO_STREAM_TOTAL_TIMEOUT_MS: 1000,
    });
    svc.buildCodewhispererRequest = async () => ({ profileArn: 'arn:aws:codeWhisperer:test', _kiroToolNameMaps: null });
    svc._buildCommonAmzHeaders = () => ({});
    svc._applySidecar = () => {};
    svc._requestWithBuilderEndpointRouting = async () => {
        requestCalls++;
        if (requestCalls === 1) {
            const stalledStream = {
                [Symbol.asyncIterator]() {
                    return { next: () => new Promise(() => {}) };
                },
                destroy() {},
            };
            return { data: stalledStream };
        }
        const okStream = (async function* () {
            yield makeEventStreamFrame('assistantResponseEvent', { content: '看门狗恢复' });
            yield makeEventStreamFrame('metadataEvent', { stopReason: 'END_TURN' });
        })();
        okStream.destroy = () => {};
        return { data: okStream };
    };

    const events = await collect(svc.generateContentStream('claude-opus-5.5', simpleRequest()));
    assert.equal(requestCalls, 2);
    assert.equal(summarize(events).text, '看门狗恢复');
    assert.equal(summarize(events).stopReason, 'end_turn');
});
