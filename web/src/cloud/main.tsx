import '../styles/tokens.css';
import '../styles/global.css';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import CloudApp from './CloudApp';

createRoot(document.getElementById('root')!).render(
  <StrictMode><CloudApp /></StrictMode>,
);
