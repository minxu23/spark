import { useState } from 'react';
import { isUnauthorized, messageFor, saveWorkbenchSettings } from './api';
import type { WorkbenchModelOption, WorkbenchProvider, WorkbenchSettings } from './api';
import CloudModelField from './CloudModelField';

const PROVIDERS = { openrouter: 'OpenRouter', openai: 'OpenAI' } as const;

export default function CloudWorkbenchSettings({ token, settings, models, enabled, onSaved, onExpired }: {
  token: string;
  settings?: WorkbenchSettings;
  models?: WorkbenchModelOption[];
  enabled: boolean;
  onSaved: (settings: WorkbenchSettings) => void;
  onExpired: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  async function save(provider: WorkbenchProvider, changes: Parameters<typeof saveWorkbenchSettings>[2]) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      onSaved(await saveWorkbenchSettings(token, provider, changes));
      setNotice('设置已保存。');
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <section className="cloud-panel cloud-form" aria-label="系统设置">
    <h2>系统设置</h2>
    <p>工作台服务：{enabled ? '已连接' : '未启用'}</p>
    {settings && enabled && <>
      <p>已保存的密钥可在网页和 Android 的工作台复用。密钥加密后存在服务器上，系统管理员在技术上能解密。不想让服务器保存，就不保存，在每次提交任务时填写。可随时移除。</p>
      {(Object.keys(PROVIDERS) as WorkbenchProvider[]).map((provider) => {
        const name = PROVIDERS[provider];
        const current = settings[provider];
        return <form className="cloud-form" key={provider} onSubmit={(event) => {
          event.preventDefault();
          const form = event.currentTarget;
          const data = new FormData(form);
          const key = String(data.get('key') ?? '').trim();
          const field = form.elements.namedItem('key');
          if (field instanceof HTMLInputElement) field.value = '';
          const model = String(data.get('model') ?? '').trim();
          if (key || provider === 'openrouter') {
            void save(provider, { ...(key ? { key } : {}), ...(provider === 'openrouter' ? { model } : {}) });
          }
        }}>
          <h3>{provider === 'openrouter' ? 'AI 默认值' : '语音识别'}</h3>
          <label htmlFor={provider + '-key'}>{name} API 密钥（{current.configured ? '已配置' : '未配置'}）</label>
          <input id={provider + '-key'} name="key" type="password" autoComplete="off" maxLength={256}
            required={provider === 'openai'} disabled={busy} />
          {provider === 'openrouter' && <CloudModelField id="workbench-default-model" label="默认模型"
            options={models} value={current.model} fallback="使用服务器默认模型" disabled={busy} />}
          <div className="cloud-options">
            <button type="submit" className="btn primary" disabled={busy}>保存</button>
            {current.configured && <button type="button" className="btn" disabled={busy}
              onClick={() => void save(provider, { key: null })}>移除密钥</button>}
          </div>
        </form>;
      })}
    </>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert" className="error-banner">{error}</p>}
    <a href="/cloud-reset">重设账号密码</a>
  </section>;
}
