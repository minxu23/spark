import { useState } from 'react';
import type { WorkbenchModelOption } from './api';

const CUSTOM = 'custom-model-id';
const MORE = 'more-models';
const DEFAULT_VISIBLE = 3;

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
  const [expanded, setExpanded] = useState(false);

  if (!options?.length) return <>
    <label htmlFor={id}>{label}</label>
    <input id={id} name="model" defaultValue={value} placeholder={fallback} maxLength={160} disabled={disabled} />
  </>;

  // Show only the first three models; a chosen model further down stays visible.
  const showAll = expanded || options.length <= DEFAULT_VISIBLE;
  const shown = showAll ? options : options.filter((option, index) => index < DEFAULT_VISIBLE || option.v === choice);
  const hidden = options.length - shown.length;

  return <>
    <label htmlFor={id}>{label}</label>
    <select id={id} name={choice === CUSTOM ? undefined : 'model'} value={choice}
      onChange={(event) => {
        if (event.target.value === MORE) setExpanded(true);
        else setChoice(event.target.value);
      }} disabled={disabled}>
      <option value="">{fallback}</option>
      {shown.map((option) => <option key={option.v} value={option.v}>{option.t}</option>)}
      {hidden > 0 && <option value={MORE}>更多模型（{hidden}）…</option>}
      <option value={CUSTOM}>输入其他模型 ID</option>
    </select>
    {choice === CUSTOM && <>
      <label htmlFor={id + '-custom'}>OpenRouter 模型 ID</label>
      <input id={id + '-custom'} name="model" value={custom} onChange={(event) => setCustom(event.target.value)}
        maxLength={160} disabled={disabled} required />
    </>}
  </>;
}
