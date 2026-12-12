import { useState } from 'react';
import type { WorkbenchModelOption } from './api';

const CUSTOM = 'custom-model-id';

export default function CloudModelField({ id, label, options, value = '', fallback, disabled }: {
  id: string;
  label: string;
  options?: WorkbenchModelOption[];
  value?: string;
  fallback: string;
  disabled?: boolean;
}) {
  const [choice, setChoice] = useState(() => value && !options?.some((option) => option.v === value) ? CUSTOM : value);
  const [custom, setCustom] = useState(choice === CUSTOM ? value : '');

  if (!options?.length) return <>
    <label htmlFor={id}>{label}</label>
    <input id={id} name="model" defaultValue={value} placeholder={fallback} maxLength={160} disabled={disabled} />
  </>;

  return <>
    <label htmlFor={id}>{label}</label>
    <select id={id} name={choice === CUSTOM ? undefined : 'model'} value={choice}
      onChange={(event) => setChoice(event.target.value)} disabled={disabled}>
      <option value="">{fallback}</option>
      {options.map((option) => <option key={option.v} value={option.v}>{option.t}</option>)}
      <option value={CUSTOM}>输入其他模型 ID</option>
    </select>
    {choice === CUSTOM && <>
      <label htmlFor={id + '-custom'}>OpenRouter 模型 ID</label>
      <input id={id + '-custom'} name="model" value={custom} onChange={(event) => setCustom(event.target.value)}
        maxLength={160} disabled={disabled} required />
    </>}
  </>;
}
