import { useUiPrefsStore } from '@/stores/uiPrefsStore';
import { useAuthStore } from '@/stores/authStore';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  modelLoaded: true,
  loadedRpcServers: [] as string[],
  isStreaming: false,
  send: vi.fn(),
  abort: vi.fn(),
  meshStart: vi.fn(),
}));

vi.mock('@/hooks/useChat', () => ({
  useChat: () => ({
    messages: [],
    isStreaming: mocks.isStreaming,
    send: mocks.send,
    abort: mocks.abort,
  }),
}));
vi.mock('@/hooks/useHealth', () => ({
  useHealth: () => ({ modelLoaded: mocks.modelLoaded, nCtxLoaded: 8192, loadedRpcServers: mocks.loadedRpcServers, loadedPipeline: null }),
}));
vi.mock('@/hooks/useSettings', () => ({
  useSettings: () => ({ settings: null, isLoaded: false }),
}));
vi.mock('@/components/chat/ModelSelector', () => ({ ModelSelector: () => null }));
vi.mock('@/lib/sidecarPersist', () => ({ persistUiPref: vi.fn() }));

import { ChatView } from './ChatView';
import { useChatStore } from '@/stores/chatStore';
import { useMeshStore } from '@/stores/meshStore';

const chat = () => (
  <MemoryRouter>
    <ChatView />
  </MemoryRouter>
);

function openScopes() {
  fireEvent.click(screen.getByRole('button', { name: /Routing scope:/ }));
  return within(screen.getByRole('listbox', { name: 'Routing scope' }));
}

beforeEach(() => {
  useUiPrefsStore.setState({ localUseEnabled: false });
  useAuthStore.setState({ session: { memberId: 'member', token: '', expiresAt: '' }, hasPersistedToken: false, authFailureKind: null });
  mocks.loadedRpcServers = [];
  mocks.modelLoaded = true;
  mocks.isStreaming = false;
  mocks.send.mockReset().mockResolvedValue(undefined);
  mocks.abort.mockReset();
  mocks.meshStart.mockReset();
  useChatStore.setState({
    routingScope: 'local',
    networkMode: false,
    householdMode: false,
    activeCircleId: null,
    networkModelSlug: 'example-model',
  });
  useMeshStore.setState({ peers: [], status: null, bridge: 'reachable', start: mocks.meshStart });
});

describe('Chat routing disclosure and recovery', () => {
  it('offers local and household scopes and gates household on reachable peers', () => {
    render(chat());
    const scopes = openScopes();
    const household = scopes.getByRole('option', { name: /My machines/ });
    expect(household).toBeDisabled();
    expect(household).toHaveTextContent('No paired machines reachable');
    expect(useChatStore.getState().routingScope).toBe('local');
  });

  it('switches to household scope when a paired peer is reachable', () => {
    useMeshStore.setState({
      peers: [{ node_id: 'p1', node_name: 'mac-mini', mesh_ip: '100.64.0.2', wg_public_key: 'k', reachable: true } as never],
      status: { mesh_status: 'running', node_id: 'self-node', mesh_ip: '100.64.0.1' } as never,
      bridge: 'reachable',
      start: mocks.meshStart,
    });
    render(chat());
    const scopes = openScopes();
    const household = scopes.getByRole('option', { name: /My machines/ });
    expect(household).toBeEnabled();
    fireEvent.click(household);
    expect(useChatStore.getState().routingScope).toBe('household');
    expect(mocks.send).not.toHaveBeenCalled();
  });

  it('falls back to local scope when all household peers drop', async () => {
    useChatStore.setState({ routingScope: 'household', householdMode: true });
    render(chat());
    await waitFor(() => expect(useChatStore.getState().routingScope).toBe('local'));
  });
});
