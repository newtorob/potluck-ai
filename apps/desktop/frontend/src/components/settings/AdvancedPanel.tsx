/**
 * AdvancedPanel - Advanced settings tab.
 *
 * Contains model storage path, startup restore toggle, and coordinator URL.
 */

import { cn } from '@/components/ui/cn';
import { ModelPathPanel } from '@/components/settings/ModelPathPanel';
import { CooperativeConnectionPanel } from '@/components/settings/CooperativeConnectionPanel';
import type { PotluckSettingsPatch, PotluckSettings } from '@/lib/localApi';

interface AdvancedPanelProps {
  settings: PotluckSettings;
  isSaving: boolean;
  saveError: string | null;
  onUpdate: (patch: PotluckSettingsPatch) => Promise<void>;
}

interface ToggleRowProps {
  id: string;
  label: string;
  description: string;
  checked: boolean;
  disabled: boolean;
  onChange: (checked: boolean) => void;
}

function ToggleRow({ id, label, description, checked, disabled, onChange }: ToggleRowProps) {
  return (
    <div className="flex items-start justify-between gap-4 py-3 border-b border-border last:border-0">
      <div className="flex flex-col gap-0.5 min-w-0">
        <label htmlFor={id} className="text-sm font-medium text-foreground cursor-pointer">
          {label}
        </label>
        <p className="text-xs text-muted-foreground">{description}</p>
      </div>
      <button
        id={id}
        role="switch"
        type="button"
        aria-checked={checked}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          'relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full',
          'transition-colors duration-200',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
          'disabled:cursor-not-allowed disabled:opacity-50',
          checked ? 'bg-primary' : 'bg-muted',
        )}
        aria-label={label}
      >
        <span
          className={cn(
            'pointer-events-none inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm',
            'transition-transform duration-200',
            checked ? 'translate-x-[18px]' : 'translate-x-[3px]',
          )}
        />
      </button>
    </div>
  );
}

function StartupSection({
  settings,
  isSaving,
  onUpdate,
}: Pick<AdvancedPanelProps, 'settings' | 'isSaving' | 'onUpdate'>) {
  return (
    <div className="rounded-xl border border-border bg-card p-5 space-y-3">
      <h2 className="font-serif text-[11px] italic text-muted-foreground tracking-hearth-label">
        Startup
      </h2>
      <ToggleRow
        id="autoload-on-startup"
        label="Load my last model on startup"
        description="When the Potluck engine starts, restore the last local model you loaded. Unloading or deleting it clears this choice. Turn off to start with no model loaded."
        checked={settings.ui['potluck.autoload_on_startup'] !== 'false'}
        disabled={isSaving}
        onChange={(v) => {
          void onUpdate({ ui: { 'potluck.autoload_on_startup': String(v) } }).catch(() => {
            /* saveError shown by SettingsView */
          });
        }}
      />
    </div>
  );
}

export function AdvancedPanel({ settings, isSaving, saveError, onUpdate }: AdvancedPanelProps) {
  return (
    <div className="space-y-6">
      {saveError && (
        <p className="text-sm text-destructive" role="alert">
          {saveError}
        </p>
      )}

      <ModelPathPanel settings={settings} />

      <StartupSection settings={settings} isSaving={isSaving} onUpdate={onUpdate} />

      <CooperativeConnectionPanel />
    </div>
  );
}
