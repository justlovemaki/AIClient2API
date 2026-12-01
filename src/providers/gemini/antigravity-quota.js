const QUOTA_WINDOWS = ['weekly', '5h'];

export function hasSharedGeminiQuota(windows) {
    return windows.some(({ bucketId, label, window }) => bucketId === `gemini-${window}` ||
        (!bucketId && /^(gemini|gemini models)$/i.test(label)));
}

export function parseAntigravityQuotaWindows(data) {
    const windows = new Map();
    const seen = new Set();

    function addBucket(bucket, group) {
        if (!bucket || bucket.disabled || !QUOTA_WINDOWS.includes(bucket.window)) return;
        const { window } = bucket;
        const resetTime = bucket.resetTime ?? bucket.reset_time;
        const rawId = bucket.bucketId ?? bucket.bucket_id;
        const bucketId = typeof rawId === 'string' && rawId.trim() ? rawId.trim() : null;
        const label = [group?.displayName, group?.display_name, bucket.displayName, bucket.display_name,
            group?.groupId, group?.group_id, bucketId].find(value => typeof value === 'string' && value.trim())?.trim();
        if (!label) return;

        const fraction = bucket.remainingFraction ?? bucket.remaining_fraction ?? bucket.remaining?.remainingFraction;
        let balance;
        if (fraction != null) {
            if (!Number.isFinite(fraction) || fraction < 0 || fraction > 1) return;
            balance = { remainingFraction: fraction };
        } else {
            const amount = bucket.remainingAmount ?? bucket.remaining_amount ?? bucket.remaining?.remainingAmount;
            if (!(typeof amount === 'string' && /^\d+$/.test(amount)) &&
                !(Number.isSafeInteger(amount) && amount >= 0)) return;
            balance = { remainingAmount: String(amount) };
        }

        const id = JSON.stringify([window, bucketId, bucketId ? null : label]);
        const existing = windows.get(id);
        if (!existing || (balance.remainingFraction ?? Infinity) < (existing.remainingFraction ?? Infinity)) {
            windows.set(id, { id, bucketId, label, window, ...balance,
                resetTime: typeof resetTime === 'string' ? resetTime : null });
        }
    }

    for (let summary = data; summary && typeof summary === 'object' && !seen.has(summary);
        summary = summary.quotaSummary ?? summary.quota_summary) {
        seen.add(summary);
        if (Array.isArray(summary.groups)) {
            for (const group of summary.groups) {
                if (group?.disabled || !Array.isArray(group?.buckets)) continue;
                for (const bucket of group.buckets) addBucket(bucket, group);
            }
        }
        if (Array.isArray(summary.buckets)) {
            for (const bucket of summary.buckets) addBucket(bucket);
        }
    }

    return [...windows.values()].sort((a, b) => a.label.localeCompare(b.label) ||
        QUOTA_WINDOWS.indexOf(a.window) - QUOTA_WINDOWS.indexOf(b.window));
}
