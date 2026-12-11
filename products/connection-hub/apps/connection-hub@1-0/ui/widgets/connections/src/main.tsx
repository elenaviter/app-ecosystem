import React from 'react';
import { createRoot } from 'react-dom/client';
import { Provider } from 'react-redux';
import App from './App';
import { store } from './app/store';
import { startAnonymize } from './features/anonymize/anonymizeState';
import './styles.css';

const container = document.getElementById('root');
if (!container) {
  throw new Error('Connections widget: #root element not found');
}

// W1347: the person's Anonymize switch (shared with the board by one browser-storage key) watches the whole page.
startAnonymize(document.body);

createRoot(container).render(
  <React.StrictMode>
    <Provider store={store}>
      <App />
    </Provider>
  </React.StrictMode>,
);
