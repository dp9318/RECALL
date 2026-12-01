import { useState, useEffect } from 'react';
import { Link } from 'react-router-dom';
import { Button, RecallLogo } from '../ui';
import { api, type HealthStatus } from '../../api';

interface HeaderProps {
  onMenuClick: () => void;
}

export function Header({ onMenuClick }: HeaderProps) {
  const [health, setHealth] = useState<HealthStatus | null>(null);
  const [checkingHealth, setCheckingHealth] = useState(false);

  const checkHealth = async () => {
    setCheckingHealth(true);
    try {
      const h = await api.getHealth();
      setHealth(h);
    } catch {
      setHealth({
        status: 'unhealthy',
        api_version: 'unknown',
        database_connected: false,
        chromadb_connected: false,
        local_llm_available: false,
        timestamp: new Date().toISOString(),
      });
    } finally {
      setCheckingHealth(false);
    }
  };

  useEffect(() => {
    checkHealth();
  }, []);

  return (
    <header className="sticky top-0 z-30 bg-surface border-b border-border w-full">
      <div className="max-w-7xl mx-auto flex items-center justify-between h-14 px-4 sm:px-6 lg:px-8">
        <div className="flex items-center gap-3 min-w-0">
          <Button
            variant="ghost"
            size="sm"
            onClick={onMenuClick}
            className="lg:hidden p-2 text-text-secondary hover:text-text-primary"
            aria-label="Open navigation menu"
          >
            <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
            </svg>
          </Button>

          <Link
            to="/overview"
            className="lg:hidden flex items-center flex-shrink-0"
            aria-label="RECALL Dashboard"
          >
            <RecallLogo size="sm" />
          </Link>
        </div>

        <div className="flex items-center gap-2 flex-shrink-0">
          <Button
            variant="ghost"
            size="sm"
            onClick={checkHealth}
            disabled={checkingHealth}
            aria-label={checkingHealth ? 'Checking connection...' : 'Check API connection'}
            className="px-2 sm:px-3 text-text-secondary hover:text-text-primary"
          >
            {health ? (
              <>
                <span
                  className={`w-2 h-2 rounded-full ${
                    health.status === 'healthy'
                      ? 'bg-success'
                      : health.status === 'degraded'
                      ? 'bg-warning'
                      : 'bg-error'
                  }`}
                  aria-hidden="true"
                />
                <span className="hidden md:inline text-xs font-medium ml-1.5">
                  {health.status === 'healthy'
                    ? 'Connected'
                    : health.status === 'degraded'
                    ? 'Degraded'
                    : 'Disconnected'}
                </span>
              </>
            ) : (
              <span className="w-2 h-2 rounded-full bg-text-muted" aria-hidden="true" />
            )}
          </Button>

          <Button variant="primary" size="sm" asChild>
            <Link to="/chat" aria-label="Ask RECALL" className="inline-flex items-center gap-1.5">
              <span>Ask</span>
            </Link>
          </Button>
        </div>
      </div>

      {health && health.status !== 'healthy' && (
        <div className="border-t border-border px-4 sm:px-6 lg:px-8 py-2 bg-surface-hover text-xs text-error">
          <div className="max-w-7xl mx-auto flex items-center justify-between gap-4 flex-wrap">
            <span>
              Database: {health.database_connected ? 'Connected' : 'Disconnected'} | ChromaDB:{' '}
              {health.chromadb_connected ? 'Connected' : 'Disconnected'}
            </span>
            <Button variant="ghost" size="sm" onClick={checkHealth} className="text-error">
              Retry
            </Button>
          </div>
        </div>
      )}
    </header>
  );
}
