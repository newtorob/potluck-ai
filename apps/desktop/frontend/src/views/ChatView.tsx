import { hasAccountAccess, useAuthStore } from '@/stores/authStore';
import { useUiPrefsStore } from '@/stores/uiPrefsStore';
/**
 * ChatView - main chat interface route (/chat).
 *
 * Layout:
 *   Top bar:   ModelSelector + ScopeSelector (Local | My machines) + generation options
 *   Middle:    MessageList (auto-scroll, smart scroll-up detection)
 *   Bottom:    Composer (send/stop, keyboard shortcuts)
 *   Empty state: centered card with model name + 3 example-prompt pills
 */

import { type ReactNode, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Thermometer, Hash, Layers, Cpu, Home, ChevronDown, Check, SlidersHorizontal } from 'lucide-react';
import { getConnectedPeers } from '@/lib/meshDiagnostics';
import { cn } from '@/components/ui/cn';
import { MessageList } from '@/components/chat/MessageList';
import { Composer } from '@/components/chat/Composer';
import { ModelSelector } from '@/components/chat/ModelSelector';
import { useChat } from '@/hooks/useChat';
import { useSettings } from '@/hooks/useSettings';
import { useHealth } from '@/hooks/useHealth';
import { ViewHeader } from '@/components/layout/ViewHeader';
import { useChatStore } from '@/stores/chatStore';
import type { RoutingScope } from '@/stores/chatStore';
import { useMeshStore } from '@/stores/meshStore';
import { ROUTING_PRIVACY_COPY } from '@/lib/routingPrivacyCopy';
import { PotluckLogo } from '@/components/brand/PotluckLogo';

const EXAMPLE_PROMPTS = [
  'What should I cook tonight with what’s already in my fridge?',
  'Help me draft an honest two-paragraph note to a friend I’ve been ignoring',
  'Explain the tradeoffs of running AI locally versus in the cloud, plainly',
];

export function ChatView() {
  const navigate = useNavigate();
  const {
    messages,
    isStreaming,
    send,
    abort,
  } = useChat();

  const { settings, isLoaded: settingsLoaded } = useSettings();
  const { modelLoaded, nCtxLoaded, loadedRpcServers, loadedPipeline } = useHealth();
  const accountAvailable = useAuthStore(hasAccountAccess);
  const localUseEnabled = useUiPrefsStore((s) => s.localUseEnabled);
  const remoteRuntime = (!accountAvailable || localUseEnabled) && ((loadedRpcServers?.length ?? 0) > 0 || loadedPipeline !== null && loadedPipeline !== undefined);

  const savedRoutingScope = useChatStore((s) => s.routingScope);
  const routingScope: RoutingScope = accountAvailable && !localUseEnabled && savedRoutingScope === 'household' ? 'household' : 'local';
  const setRoutingScope = useChatStore((s) => s.setRoutingScope);

  const householdPeersReachable = useMeshStore(
    (s) => getConnectedPeers(s).length > 0,
  );
  const meshBridge = useMeshStore((s) => s.bridge);
  const meshStart = useMeshStore((s) => s.start);
  useEffect(() => {
    meshStart();
  }, [meshStart]);

  // Auto-clear household scope if no peers are reachable anymore.
  useEffect(() => {
    if (routingScope === 'household' && meshBridge !== 'unknown' && !householdPeersReachable) {
      setRoutingScope('local');
    }
  }, [routingScope, meshBridge, householdPeersReachable, setRoutingScope]);

  const householdMode = routingScope === 'household';
  const sendReady = !remoteRuntime && (modelLoaded || householdMode);
  const isEmpty = messages.length === 0;

  async function handleSend(content: string) {
    await send(content);
  }

  function goToHardwareSettings() {
    navigate('/settings?tab=hardware');
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <ViewHeader
        title="Chat"
        className="relative"
        tools={
          <>
            <ModelSelector disabled={isStreaming || householdMode} />

            <ScopeSelector
              scope={routingScope}
              onChange={(scope) => {
                if (scope !== 'local' && !hasAccountAccess(useAuthStore.getState())) return;
                setRoutingScope(scope);
                if (scope !== 'local') useUiPrefsStore.getState().setLocalUseEnabled(false);
              }}
              accountAvailable={accountAvailable}
              disabled={isStreaming}
              householdAvailable={householdPeersReachable}
            />

            <details
              className="relative"
              onKeyDown={(event) => {
                if (event.key === 'Escape') {
                  event.currentTarget.open = false;
                  event.currentTarget.querySelector('summary')?.focus();
                }
              }}
            >
              <summary className="flex cursor-pointer list-none items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                <SlidersHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
                Options
              </summary>
              <div className="absolute right-0 top-full z-30 mt-2 w-64 rounded-lg border border-border bg-popover p-3 shadow-hearth">
                <p className="mb-3 text-xs font-medium text-popover-foreground">Generation settings</p>
                <div className="flex flex-col items-stretch gap-2 text-xs text-muted-foreground">
                  <InfoChip
                    icon={<Thermometer className="h-3 w-3" />}
                    aria-label="Edit temperature in settings"
                    onClick={goToHardwareSettings}
                  >
                    {!settingsLoaded || !settings ? (
                      <span className="inline-block h-3 w-6 animate-hearth-pulse rounded bg-muted" aria-hidden="true" />
                    ) : (
                      settings.runtime.temperature > 2
                        ? 'Temp default'
                        : `Temp ${settings.runtime.temperature.toFixed(1)}`
                    )}
                  </InfoChip>

                  <InfoChip
                    icon={<Hash className="h-3 w-3" />}
                    aria-label="Edit max output tokens in settings"
                    onClick={goToHardwareSettings}
                  >
                    {!settingsLoaded || !settings ? (
                      <span className="inline-block h-3 w-8 animate-hearth-pulse rounded bg-muted" aria-hidden="true" />
                    ) : (
                      `Max ${settings.runtime.max_tokens.toLocaleString()}`
                    )}
                  </InfoChip>

                  <InfoChip
                    icon={<Layers className="h-3 w-3" />}
                    aria-label="Edit context size in settings"
                    onClick={goToHardwareSettings}
                  >
                    {!settingsLoaded || !settings ? (
                      <span className="inline-block h-3 w-8 animate-hearth-pulse rounded bg-muted" aria-hidden="true" />
                    ) : nCtxLoaded != null ? (
                      `Ctx ${nCtxLoaded.toLocaleString()}`
                    ) : (
                      <span
                        className="text-muted-foreground"
                        title="Applies when a model is loaded"
                      >
                        {settings.runtime.context_size === 0
                          ? 'Ctx auto'
                          : `Ctx ${settings.runtime.context_size.toLocaleString()}`}
                      </span>
                    )}
                  </InfoChip>
                </div>
              </div>
            </details>
          </>
        }
      />

      {isEmpty ? (
        <EmptyState
          modelLoaded={sendReady}
          remoteRuntime={remoteRuntime}
          onSelectPrompt={(p) => void handleSend(p)}
          onGoToModels={() => navigate('/models')}
        />
      ) : (
        <MessageList messages={messages} isStreaming={isStreaming} />
      )}

      {remoteRuntime && (
        <div role="alert" className="mx-4 mb-3 rounded-lg border border-border bg-card p-3 text-sm text-muted-foreground">
          The loaded model uses other machines. Load a model on this machine to continue locally.{' '}
          <button type="button" onClick={() => navigate('/models')} className="rounded-sm text-primary underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">Open Models</button>
          {accountAvailable && <button type="button" onClick={() => {
            if (!hasAccountAccess(useAuthStore.getState())) return;
            setRoutingScope('local');
            useUiPrefsStore.getState().setLocalUseEnabled(false);
          }} className="ml-3 rounded-sm text-primary underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">Use this model</button>}
        </div>
      )}
      <Composer
        onSend={(content) => void handleSend(content)}
        onStop={abort}
        isStreaming={isStreaming}
        modelLoaded={sendReady}
        routingScope={routingScope}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// ScopeSelector - Local vs My machines routing scope picker
// ---------------------------------------------------------------------------

interface ScopeTierConfig {
  scope: RoutingScope;
  label: string;
  shortLabel: string;
  icon: typeof Cpu;
  hint: string;
  unavailableReason?: string;
}

interface ScopeSelectorProps {
  accountAvailable: boolean;
  scope: RoutingScope;
  onChange: (scope: RoutingScope) => void;
  disabled: boolean;
  householdAvailable: boolean;
}

function ScopeSelector({
  accountAvailable,
  scope,
  onChange,
  disabled,
  householdAvailable,
}: ScopeSelectorProps) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    function handleClick(e: MouseEvent) {
      if (
        triggerRef.current && !triggerRef.current.contains(e.target as Node) &&
        menuRef.current && !menuRef.current.contains(e.target as Node)
      ) {
        setOpen(false);
      }
    }
    function handleKey(e: KeyboardEvent) {
      if (e.key === 'Escape') setOpen(false);
    }
    document.addEventListener('mousedown', handleClick);
    document.addEventListener('keydown', handleKey);
    return () => {
      document.removeEventListener('mousedown', handleClick);
      document.removeEventListener('keydown', handleKey);
    };
  }, [open]);

  const tiers: ScopeTierConfig[] = [
    {
      scope: 'local',
      label: 'Local only',
      shortLabel: 'Local',
      icon: Cpu,
      hint: ROUTING_PRIVACY_COPY.local,
    },
    {
      scope: 'household',
      label: 'My machines',
      shortLabel: 'My machines',
      icon: Home,
      hint: ROUTING_PRIVACY_COPY.household,
      ...(!householdAvailable && {
        unavailableReason: 'No paired machines reachable. Pair a machine in Household first.',
      }),
    },
  ];

  if (!accountAvailable) {
    for (const tier of tiers) {
      if (tier.scope !== 'local') tier.unavailableReason = 'Sign in from Settings → Account to use this scope.';
    }
  }

  const active = tiers.find((t) => t.scope === scope) ?? tiers[0]!;
  const ActiveIcon = active.icon;

  function isTierInteractable(tier: ScopeTierConfig): boolean {
    if (disabled) return false;
    if (tier.unavailableReason !== undefined) return false;
    return true;
  }

  function handleSelect(tier: ScopeTierConfig) {
    if (!isTierInteractable(tier)) return;
    onChange(tier.scope);
    setOpen(false);
  }

  function handleMenuKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    const items = menuRef.current?.querySelectorAll<HTMLButtonElement>('button[data-tier]');
    if (!items || items.length === 0) return;
    const current = document.activeElement as HTMLButtonElement | null;
    const currentIdx = current ? Array.from(items).indexOf(current) : -1;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      items[(currentIdx + 1) % items.length]?.focus();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      items[(currentIdx - 1 + items.length) % items.length]?.focus();
    } else if (e.key === 'Tab') {
      setOpen(false);
    }
  }

  return (
    <div className="flex items-center gap-1.5">
      <div className="sm:relative">
        <button
          ref={triggerRef}
          type="button"
          data-testid="scope-selector-trigger"
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-label={`Routing scope: ${active.label}. Click to change.`}
          disabled={disabled}
          onClick={() => setOpen((v) => !v)}
          className={cn(
            'flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium',
            'transition-colors duration-fast border',
            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            scope !== 'local'
              ? 'border-primary/30 bg-primary/10 text-primary hover:bg-primary/15'
              : 'border-border/60 text-muted-foreground hover:text-foreground hover:border-border',
            disabled && 'cursor-not-allowed opacity-50',
          )}
        >
          <ActiveIcon className="h-3 w-3" aria-hidden="true" />
          <span>{active.shortLabel}</span>
          <ChevronDown
            className={cn('h-2.5 w-2.5 transition-transform duration-fast', open && 'rotate-180')}
            aria-hidden="true"
          />
        </button>

        {open && (
          <div
            ref={menuRef}
            role="listbox"
            aria-label="Routing scope"
            onKeyDown={handleMenuKeyDown}
            className={cn(
              'absolute inset-x-4 top-full z-50 mt-1.5 sm:inset-x-auto sm:right-0',
              'sm:w-80 max-w-[calc(100vw-2rem)] max-h-[calc(100dvh-10rem)] sm:max-h-[calc(100dvh-8rem)] overflow-y-auto rounded-xl border border-border bg-popover shadow-hearth',
              'py-1.5',
            )}
          >
            {tiers.map((tier) => {
              const TierIcon = tier.icon;
              const isSelected = tier.scope === scope;
              const interactable = isTierInteractable(tier);

              return (
                <button
                  key={tier.scope}
                  type="button"
                  role="option"
                  data-tier={tier.scope}
                  aria-selected={isSelected}
                  aria-disabled={!interactable}
                  disabled={!interactable}
                  onClick={() => handleSelect(tier)}
                  className={cn(
                    'flex w-full flex-col gap-0.5 px-3 py-2.5 text-left',
                    'transition-colors duration-fast',
                    'focus-visible:outline-none focus-visible:bg-accent',
                    interactable
                      ? 'cursor-pointer hover:bg-accent'
                      : 'cursor-not-allowed opacity-60',
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <TierIcon
                        className={cn(
                          'h-3.5 w-3.5 shrink-0',
                          isSelected ? 'text-primary' : 'text-muted-foreground',
                        )}
                        aria-hidden="true"
                      />
                      <span
                        className={cn(
                          'text-xs font-medium',
                          isSelected ? 'text-primary' : 'text-foreground',
                          !interactable && 'text-muted-foreground',
                        )}
                      >
                        {tier.label}
                      </span>
                    </div>
                    {isSelected && (
                      <Check className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
                    )}
                  </div>
                  <p className="pl-[22px] text-xs leading-snug text-muted-foreground">
                    {tier.unavailableReason !== undefined
                      ? tier.unavailableReason
                      : tier.hint}
                  </p>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

interface InfoChipProps {
  icon: ReactNode;
  children: ReactNode;
  'aria-label': string;
  onClick: () => void;
}

function InfoChip({ icon, children, 'aria-label': ariaLabel, onClick }: InfoChipProps) {
  return (
    <button
      type="button"
      role="button"
      aria-label={ariaLabel}
      onClick={onClick}
      className={cn(
        'flex items-center gap-1 tabular-nums',
        'rounded px-1.5 py-0.5',
        'transition-colors duration-fast',
        'cursor-pointer hover:bg-accent hover:text-accent-foreground',
        'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
      )}
    >
      {icon}
      {children}
    </button>
  );
}

interface EmptyStateProps {
  modelLoaded: boolean;
  remoteRuntime: boolean;
  onSelectPrompt: (prompt: string) => void;
  onGoToModels: () => void;
}

function EmptyState({ modelLoaded, remoteRuntime, onSelectPrompt, onGoToModels }: EmptyStateProps) {
  return (
    <div className="relative flex flex-1 flex-col items-center justify-center gap-8 px-4 grain">
      <div className="relative z-10 flex flex-col items-center gap-4 text-center animate-fade-in-up">
        <div className="relative h-14 w-14">
          <div
            className="absolute inset-0 rounded-2xl bg-primary/15 blur-xl"
            aria-hidden="true"
          />
          <div className="relative flex h-14 w-14 items-center justify-center rounded-2xl bg-primary/12 ring-1 ring-primary/20">
            <PotluckLogo size={32} className="text-primary" aria-label="Potluck" />
          </div>
        </div>
        <div className="max-w-md">
          <h2 className="font-serif text-3xl leading-tight tracking-display text-foreground">
            {remoteRuntime ? 'Choose a model for local chat' : modelLoaded ? 'What can I help you with?' : 'No model loaded yet'}
          </h2>
          <p className="mt-2 text-sm leading-relaxed text-muted-foreground reading-measure mx-auto">
            {remoteRuntime
              ? 'Pick a model that fits on this machine to continue locally.'
              : modelLoaded
              ? 'Ask anything. Choose where your next message runs using the scope menu.'
              : 'Pick a model to load locally and we’ll be ready.'}
          </p>
        </div>
      </div>

      {!modelLoaded && (
        <button
          type="button"
          onClick={onGoToModels}
          className={cn(
            'relative z-10 rounded-lg bg-primary px-5 py-2.5 text-sm font-medium text-primary-foreground',
            'shadow-hearth-sm hover:bg-primary/90 active:scale-[0.98]',
            'transition-all duration-fast',
            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
          )}
        >
          Browse models
        </button>
      )}

      {modelLoaded && (
        <div
          className="relative z-10 flex w-full max-w-2xl flex-col gap-2"
          role="list"
          aria-label="Example prompts"
        >
          {EXAMPLE_PROMPTS.map((prompt, idx) => (
            <button
              key={prompt}
              type="button"
              role="listitem"
              onClick={() => onSelectPrompt(prompt)}
              style={{ animationDelay: `${idx * 60}ms` }}
              className={cn(
                'group flex items-center justify-between gap-3 rounded-xl border border-border/60 bg-card/60 px-4 py-3',
                'text-left text-[15px] text-foreground/90',
                'shadow-hearth-sm',
                'transition-all duration-fast',
                'hover:border-primary/35 hover:bg-card hover:text-foreground hover:shadow-hearth',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                'animate-fade-in-up',
              )}
            >
              <span>{prompt}</span>
              <span
                className="font-serif italic text-sm text-muted-foreground group-hover:text-primary transition-colors duration-fast"
                aria-hidden="true"
              >
                ask &rarr;
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
