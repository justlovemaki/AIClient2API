import {
    isKiroEnterpriseIdpAuth,
    resolveKiroTokenTypeHeader,
} from '../src/providers/claude/kiro-profile.js';

describe('Kiro tokentype header', () => {
    test('IAM Identity Center credentials are sent without a tokentype header', () => {
        for (const authMethod of ['IdC', 'idc', 'IDC']) {
            expect(isKiroEnterpriseIdpAuth(authMethod)).toBe(false);
            expect(resolveKiroTokenTypeHeader({ accessToken: 'aoa-token', authMethod })).toBeUndefined();
        }
    });

    test('Builder ID and social credentials are sent without a tokentype header', () => {
        expect(resolveKiroTokenTypeHeader({ accessToken: 'aoa-token', authMethod: 'builder-id' })).toBeUndefined();
        expect(resolveKiroTokenTypeHeader({ accessToken: 'aoa-token', authMethod: 'social' })).toBeUndefined();
        expect(resolveKiroTokenTypeHeader({ accessToken: 'aoa-token' })).toBeUndefined();
    });

    test('external IdP credentials use EXTERNAL_IDP', () => {
        for (const authMethod of ['external-idp', 'external_idp', 'ExternalIdp', 'enterprise']) {
            expect(resolveKiroTokenTypeHeader({ accessToken: 'token', authMethod })).toBe('EXTERNAL_IDP');
        }
        expect(resolveKiroTokenTypeHeader({
            accessToken: 'token',
            authMethod: 'IdC',
            identityProvider: 'EXTERNAL_IDP',
        })).toBe('EXTERNAL_IDP');
    });

    test('API keys use API_KEY regardless of the auth method', () => {
        expect(resolveKiroTokenTypeHeader({ accessToken: 'ksk_example', authMethod: 'IdC' })).toBe('API_KEY');
        expect(resolveKiroTokenTypeHeader({ accessToken: 'custom-key', apiKey: 'custom-key' })).toBe('API_KEY');
    });
});
