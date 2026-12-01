const QUOTA_WINDOWS = ['weekly', '5h'];

export function hasSharedGeminiQuota(windows) {
    return windows.some(({ bucketId, label, window }) => bucketId === `gemini-${window}` ||
        (!bucketId && /^(gemini|gemini models)$/i.test(label)));
}

export function parseAntigravityQuotaWindows(data) {
    const windows = new Map();
    if (!Array.isArray(data?.groups)) return [];

    for (const group of data.groups) {
        if (group?.disabled || !Array.isArray(group?.buckets)) continue;
        const label = [group.displayName, group.groupId].find(value => typeof value === 'string' && value.trim());
        if (!label) continue;

        for (const bucket of group.buckets) {
            if (!bucket || bucket.disabled || !QUOTA_WINDOWS.includes(bucket.window)) continue;
            const { resetTime, window } = bucket;
            const remainingFraction = bucket.remainingFraction ?? bucket.remaining?.remainingFraction;
            if (!Number.isFinite(remainingFraction) || remainingFraction < 0 || remainingFraction > 1) continue;

            const bucketId = typeof bucket.bucketId === 'string' && bucket.bucketId.trim() ? bucket.bucketId : null;
            const id = JSON.stringify([window, bucketId, bucketId ? null : group.groupId || label]);
            if (!windows.has(id) || remainingFraction < windows.get(id).remainingFraction) {
                windows.set(id, { id, bucketId, label: label.trim(), window, remainingFraction,
                    resetTime: typeof resetTime === 'string' ? resetTime : null });
            }
        }
    }

    return [...windows.values()].sort((a, b) => a.label.localeCompare(b.label) ||
        QUOTA_WINDOWS.indexOf(a.window) - QUOTA_WINDOWS.indexOf(b.window));
}
