import './styles/tokens.css';
import './styles/global.css';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { ReadPrefsProvider } from './state/readPrefs';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ReadPrefsProvider>
      <App />
    </ReadPrefsProvider>
  </StrictMode>,
);
