import { homedir } from 'node:os';
import { join, resolve } from 'node:path';

// Shared by adapters and pool aliases that use the same credential file.
// Do not automatically retry a quarantined credential; review it before restarting the worker.
const pausedCredentials = new Set();

export function getAntigravityCredentialPath(configuredPath) {
    return resolve(configuredPath || join(homedir(), '.antigravity', 'oauth_creds.json'));
}

function credentialKey(configuredPath) {
    const path = getAntigravityCredentialPath(configuredPath);
    return process.platform === 'win32' ? path.toLowerCase() : path;
}

export function pauseAntigravityCredential(configuredPath) {
    const key = credentialKey(configuredPath);
    if (pausedCredentials.has(key)) return false;
    pausedCredentials.add(key);
    return true;
}

export function isAntigravityCredentialPaused(configuredPath) {
    return pausedCredentials.has(credentialKey(configuredPath));
}

export function assertAntigravityCredentialActive(configuredPath) {
    if (!isAntigravityCredentialPaused(configuredPath)) return;
    throw Object.assign(new Error('Antigravity credential is paused after an upstream TOS_VIOLATION. Operator review required.'), {
        status: 503,
        skipErrorCount: true,
        stopCredentialRetry: true
    });
}
