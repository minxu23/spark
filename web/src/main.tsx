import './styles/tokens.css';
import './styles/global.css';
import { lazy, StrictMode, Suspense } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { ReadPrefsProvider } from './state/readPrefs';

const CloudApp = lazy(() => import('./cloud/CloudApp'));
const isCloudPage = window.location.pathname.replace(/\/+$/, '') === '/cloud';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ReadPrefsProvider>
      {isCloudPage ? (
        <Suspense fallback={<main className="container" role="status">正在打开 Spark Cloud…</main>}>
          <CloudApp />
        </Suspense>
      ) : <App />}
    </ReadPrefsProvider>
  </StrictMode>,
);
