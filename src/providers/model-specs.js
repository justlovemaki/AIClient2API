/**
 * 统一的模型目录与规格注册表（单一数据源）
 * 从 src/providers/model-catalog/*.json 加载各渠道的模型清单、默认参数、家族规则与能力元数据。
 * 新增模型时，只需编辑对应的 JSON 文件即可同时更新模型列表、Token 限制、采样参数约束与 Thinking 能力。
 */
import { readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const CATALOG_DIR = join(__dirname, 'model-catalog');

function loadCatalogJson(filename) {
    return JSON.parse(readFileSync(join(CATALOG_DIR, filename), 'utf8'));
}

const BASE_CATALOG = loadCatalogJson('base.json');
const PROVIDER_CATALOG = {
    ...loadCatalogJson('gemini.json'),
    ...loadCatalogJson('claude.json'),
    ...loadCatalogJson('openai.json'),
    ...loadCatalogJson('grok.json')
};

function compileRules(ruleList = []) {
    return ruleList.map(rule => ({
        match: new RegExp(rule.pattern),
        spec: rule.spec
    }));
}

const COMPILED_FAMILY_RULES = Object.fromEntries(
    Object.entries(BASE_CATALOG.families || {}).map(([key, rules]) => [key, compileRules(rules)])
);

const ALL_FAMILY_RULES = Object.values(COMPILED_FAMILY_RULES).flat();

const COMPILED_PROVIDER_CATALOG = Object.fromEntries(
    Object.entries(PROVIDER_CATALOG).map(([provider, entry]) => {
        const familyRules = (entry.families || []).flatMap(name => COMPILED_FAMILY_RULES[name] || []);
        const providerRules = compileRules(entry.rules || []);
        const exactModels = {};

        for (const [modelId, spec] of Object.entries(entry.models || {})) {
            exactModels[modelId.toLowerCase()] = spec || {};
            if (provider === 'gemini-antigravity' && modelId.startsWith('gemini-claude-')) {
                const upstreamKey = modelId.replace(/^gemini-claude-/, 'claude-').toLowerCase();
                if (!exactModels[upstreamKey]) {
                    exactModels[upstreamKey] = spec || {};
                }
            }
        }
        for (const [modelId, spec] of Object.entries(entry.extraMetadata || {})) {
            const key = modelId.toLowerCase();
            if (!exactModels[key]) {
                exactModels[key] = spec || {};
            }
        }

        return [
            provider,
            {
                defaults: entry.defaults || {},
                rules: [...providerRules, ...familyRules],
                exact: exactModels,
                modelIds: Object.keys(entry.models || {})
            }
        ];
    })
);

// =============================================================================
// 协议级通用默认回退常量（仅在未匹配到具体渠道/模型规格时使用）
// =============================================================================
const protocolDefaults = BASE_CATALOG.protocolDefaults || {};

export const DEFAULT_MAX_TOKENS = protocolDefaults.default?.maxOutputTokens ?? 8192;
export const DEFAULT_TEMPERATURE = protocolDefaults.default?.temperature ?? 1;
export const DEFAULT_TOP_P = protocolDefaults.default?.topP ?? 0.95;

// OpenAI
export const OPENAI_DEFAULT_MAX_TOKENS = protocolDefaults.openai?.maxOutputTokens ?? 16384;
export const OPENAI_DEFAULT_TEMPERATURE = protocolDefaults.openai?.temperature ?? 1;
export const OPENAI_DEFAULT_TOP_P = protocolDefaults.openai?.topP ?? 1;
export const OPENAI_DEFAULT_INPUT_TOKEN_LIMIT = protocolDefaults.openai?.contextLength ?? 128000;
export const OPENAI_DEFAULT_OUTPUT_TOKEN_LIMIT = protocolDefaults.openai?.maxOutputTokens ?? 16384;

// Claude
export const CLAUDE_DEFAULT_MAX_TOKENS = protocolDefaults.claude?.maxOutputTokens ?? 64000;
export const CLAUDE_DEFAULT_TEMPERATURE = protocolDefaults.claude?.temperature ?? 1;
export const CLAUDE_DEFAULT_TOP_P = protocolDefaults.claude?.topP ?? 0.95;
export const CLAUDE_DEFAULT_INPUT_TOKEN_LIMIT = protocolDefaults.claude?.contextLength ?? 200000;
export const CLAUDE_DEFAULT_OUTPUT_TOKEN_LIMIT = protocolDefaults.claude?.maxOutputTokens ?? 64000;

// Gemini
export const GEMINI_DEFAULT_MAX_TOKENS = protocolDefaults.gemini?.maxOutputTokens ?? 65536;
export const GEMINI_DEFAULT_TEMPERATURE = protocolDefaults.gemini?.temperature ?? 1;
export const GEMINI_DEFAULT_TOP_P = protocolDefaults.gemini?.topP ?? 0.95;
export const GEMINI_DEFAULT_INPUT_TOKEN_LIMIT = protocolDefaults.gemini?.contextLength ?? 1048576;
export const GEMINI_DEFAULT_OUTPUT_TOKEN_LIMIT = protocolDefaults.gemini?.maxOutputTokens ?? 65536;

// OpenAI Responses
export const OPENAI_RESPONSES_DEFAULT_MAX_TOKENS = protocolDefaults.openaiResponses?.maxOutputTokens ?? 128000;
export const OPENAI_RESPONSES_DEFAULT_TEMPERATURE = protocolDefaults.openaiResponses?.temperature ?? 1;
export const OPENAI_RESPONSES_DEFAULT_TOP_P = protocolDefaults.openaiResponses?.topP ?? 1;
export const OPENAI_RESPONSES_DEFAULT_INPUT_TOKEN_LIMIT = protocolDefaults.openaiResponses?.contextLength ?? 400000;
export const OPENAI_RESPONSES_DEFAULT_OUTPUT_TOKEN_LIMIT = protocolDefaults.openaiResponses?.maxOutputTokens ?? 128000;

export const PROVIDER_DEFAULT_SPECS = Object.fromEntries(
    Object.entries(COMPILED_PROVIDER_CATALOG).map(([provider, entry]) => [provider, entry.defaults])
);

export const PROVIDER_MODEL_SPECS = COMPILED_PROVIDER_CATALOG;

/**
 * 从统一目录派生各渠道内置支持的模型列表（供 provider-models.js 使用）
 */
export function getCatalogProviderModels() {
    return Object.fromEntries(
        Object.entries(COMPILED_PROVIDER_CATALOG).map(([provider, entry]) => [provider, [...entry.modelIds]])
    );
}

function normalizeProviderType(providerType) {
    if (!providerType || typeof providerType !== 'string') return '';
    if (COMPILED_PROVIDER_CATALOG[providerType]) {
        return providerType;
    }
    for (const key of Object.keys(COMPILED_PROVIDER_CATALOG)) {
        if (providerType.startsWith(key + '-')) {
            return key;
        }
    }
    return providerType;
}

function normalizeModelId(modelName) {
    if (!modelName || typeof modelName !== 'string') return '';
    return modelName
        .trim()
        .replace(/^models\//, '')
        .replace(/^[^:]+:/, '')
        .replace(/\([^()]+\)$/, '')
        .toLowerCase();
}

/**
 * 解析指定渠道和模型的真实默认规格参数
 * 合并顺序：协议兜底 -> 渠道 defaults -> 家族规则/渠道规则 -> 精确模型覆盖
 */
export function getModelDefaultSpec(modelName, providerType = null) {
    const normalizedProvider = normalizeProviderType(providerType);
    const normalizedModel = normalizeModelId(modelName);
    const providerEntry = COMPILED_PROVIDER_CATALOG[normalizedProvider];
    const providerDefaults = providerEntry?.defaults || {};

    let ruleSpec = null;
    if (providerEntry && normalizedModel && providerEntry.rules.length > 0) {
        const rule = providerEntry.rules.find(r => r.match.test(normalizedModel));
        if (rule) {
            ruleSpec = rule.spec;
        }
    } else if (!providerEntry && normalizedModel) {
        const globalRule = ALL_FAMILY_RULES.find(r => r.match.test(normalizedModel));
        if (globalRule) {
            ruleSpec = globalRule.spec;
        }
    }

    const exactSpec = (providerEntry && normalizedModel) ? providerEntry.exact[normalizedModel] : null;

    return {
        contextLength: OPENAI_DEFAULT_INPUT_TOKEN_LIMIT,
        maxOutputTokens: DEFAULT_MAX_TOKENS,
        ...providerDefaults,
        ...ruleSpec,
        ...exactSpec
    };
}

/**
 * 获取 Claude 协议请求的默认 max_tokens（按模型真实输出上限）
 */
export function getClaudeDefaultMaxTokens(modelName, providerType = 'claude-custom') {
    const spec = getModelDefaultSpec(modelName, providerType);
    return spec.maxOutputTokens || CLAUDE_DEFAULT_MAX_TOKENS;
}

/**
 * 获取 OpenAI 协议请求的默认 max_tokens（按模型真实输出上限）
 */
export function getOpenAIDefaultMaxTokens(modelName, providerType = 'openai-custom') {
    const spec = getModelDefaultSpec(modelName, providerType);
    return spec.maxOutputTokens || OPENAI_DEFAULT_MAX_TOKENS;
}

/**
 * 获取 Gemini 协议请求的默认 maxOutputTokens（按模型真实输出上限）
 */
export function getGeminiDefaultMaxTokens(modelName, providerType = 'gemini-cli-oauth') {
    const spec = getModelDefaultSpec(modelName, providerType);
    return spec.maxOutputTokens || GEMINI_DEFAULT_MAX_TOKENS;
}
