// Same-origin only; operator credentials never enter URLs or browser storage.
export class OperatorClient {
    constructor(token, transport = fetch) { this.token = token; this.transport = (...args) => transport(...args); }
    async request(path, body, key) {
        if (!/^\/(me|examiners|sessions(?:\/[A-Za-z0-9_-]+(?:\/(?:bind|configure|start|end|void))?)?)$/.test(path)) throw new Error('INVALID_PATH');
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 12000);
        try {
            const response = await this.transport('/api/interview-management' + path, {
                method: body === undefined ? 'GET' : 'POST', credentials: 'omit', cache: 'no-store',
                redirect: 'error', signal: controller.signal,
                headers: {Authorization: 'Bearer ' + this.token, ...(body === undefined ? {} : {'Content-Type': 'application/json', 'Idempotency-Key': key})},
                ...(body === undefined ? {} : {body: JSON.stringify(body)}),
            });
            const data = await response.json();
            if (!response.ok) { const e = new Error(data.detail?.code || 'HTTP_' + response.status); e.definite = true; throw e; }
            return data;
        } finally { clearTimeout(timeout); }
    }
}
export function operation(path, body, key = crypto.randomUUID()) {
    // Capture a snapshot: retries must not use edited form fields.
    return Object.freeze({path, body: Object.freeze({...body}), key});
}
