import { describe, it, expect, vi, afterEach } from 'vitest';
import { screen, waitFor, cleanup, fireEvent, within } from '@testing-library/react';
import { render } from '../utils';
import { PrinterSelector } from '../../components/PrintModal/PrinterSelector';
import type { Printer, PrinterStatus } from '../../api/client';
import type { PrinterMappingResult } from '../../hooks/useMultiPrinterFilamentMapping';
import type { FilamentRequirement, LoadedFilament } from '../../hooks/useFilamentMapping';

afterEach(() => {
  cleanup();
});

const mockPrinters: Printer[] = [
  {
    id: 1,
    name: 'A1-1',
    serial_number: 'SN001',
    ip_address: '192.168.1.11',
    access_code: '12345678',
    model: 'A1',
    is_active: true,
    auto_archive: true,
    created_at: '2026-01-01T00:00:00Z',
  },
  {
    id: 2,
    name: 'A1-2',
    serial_number: 'SN002',
    ip_address: '192.168.1.12',
    access_code: '12345678',
    model: 'A1',
    is_active: true,
    auto_archive: true,
    created_at: '2026-01-01T00:00:00Z',
  },
];

const mockFilamentReqs: { filaments: FilamentRequirement[] } = {
  filaments: [
    { slot_id: 1, type: 'PETG', color: '#FFFFFF', used_grams: 100.8 },
  ],
};

function makeAmsPrinterResult(overrides: Partial<PrinterMappingResult> = {}): PrinterMappingResult {
  const loadedFilaments: LoadedFilament[] = [
    {
      type: 'PLA',
      color: '#FF0000',
      colorName: 'Red',
      amsId: 0,
      trayId: 0,
      isHt: false,
      isExternal: false,
      label: 'A1',
      globalTrayId: 0,
      traySubBrands: 'PLA Basic',
      remain: 80,
    },
    {
      type: 'PETG',
      color: '#FFFFFF',
      colorName: 'Jade White',
      amsId: 0,
      trayId: 1,
      isHt: false,
      isExternal: false,
      label: 'A2',
      globalTrayId: 1,
      traySubBrands: 'PETG HF',
      remain: 60,
    },
  ];

  const status: PrinterStatus = {
    id: 2,
    name: 'A1-2',
    connected: true,
    state: 'IDLE',
    ams_exists: true,
    ams: [
      {
        id: 0,
        tray: [
          { id: 0, tray_type: 'PLA', tray_color: 'FF0000FF', tray_sub_brands: 'PLA Basic' },
          { id: 1, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_sub_brands: 'PETG HF' },
        ],
      },
    ],
  };

  return {
    printerId: 2,
    printerName: 'A1-2',
    status,
    isLoading: false,
    loadedFilaments,
    autoMapping: [1],
    finalMapping: [1],
    matchStatus: 'full',
    exactMatches: 1,
    typeOnlyMatches: 0,
    missingTypes: 0,
    totalSlots: 1,
    config: {
      useDefault: false,
      manualMappings: {},
      autoConfigured: false,
    },
    ...overrides,
  };
}

function makeExternalPrinterResult(): PrinterMappingResult {
  const loadedFilaments: LoadedFilament[] = [
    {
      type: 'PETG',
      color: '#FFFFFF',
      colorName: 'Jade White',
      amsId: -1,
      trayId: 0,
      isHt: false,
      isExternal: true,
      label: 'External',
      globalTrayId: 254,
      traySubBrands: 'PETG',
      remain: 90,
    },
  ];

  const status: PrinterStatus = {
    id: 1,
    name: 'A1-1',
    connected: true,
    state: 'IDLE',
    ams_exists: false,
    ams: [],
    vt_tray: [{ id: 0, tray_type: 'PETG', tray_color: 'FFFFFFFF' }],
  };

  return {
    printerId: 1,
    printerName: 'A1-1',
    status,
    isLoading: false,
    loadedFilaments,
    autoMapping: [254],
    finalMapping: [254],
    matchStatus: 'full',
    exactMatches: 1,
    typeOnlyMatches: 0,
    missingTypes: 0,
    totalSlots: 1,
    config: {
      useDefault: false,
      manualMappings: {},
      autoConfigured: false,
    },
  };
}

describe('PrinterSelector InlineMappingEditor — visual spool cards', () => {
  it('renders Bambu Studio visual spool cards for both external and AMS printers', async () => {
    render(
      <PrinterSelector
        printers={mockPrinters}
        selectedPrinterIds={[1, 2]}
        onMultiSelect={() => {}}
        allowMultiple
        printerMappingResults={[makeExternalPrinterResult(), makeAmsPrinterResult()]}
        filamentReqs={mockFilamentReqs}
        onAutoConfigurePrinter={() => {}}
        onUpdatePrinterConfig={() => {}}
      />,
    );

    await waitFor(() => {
      expect(screen.getAllByText(/Click to change slot assignment/i)).toHaveLength(2);
    });

    // Both cards render T1 badge and PETG type
    expect(screen.getAllByText('T1')).toHaveLength(2);
    expect(screen.getAllByText('PETG')).toHaveLength(2);
    // Loaded slot labels on bottom spool triggers
    expect(screen.getByText('External')).toBeInTheDocument();
    expect(screen.getByText('A2')).toBeInTheDocument();
  });

  it('opens AMS slot picker popup on card click and updates printer config on slot selection', async () => {
    const onUpdatePrinterConfig = vi.fn();

    render(
      <PrinterSelector
        printers={mockPrinters}
        selectedPrinterIds={[1, 2]}
        onMultiSelect={() => {}}
        allowMultiple
        printerMappingResults={[
          { ...makeExternalPrinterResult(), config: { useDefault: true, manualMappings: {}, autoConfigured: false } },
          makeAmsPrinterResult(),
        ]}
        filamentReqs={mockFilamentReqs}
        onAutoConfigurePrinter={() => {}}
        onUpdatePrinterConfig={onUpdatePrinterConfig}
      />,
    );

    const trigger = await waitFor(() =>
      screen.getByRole('button', { name: /A2/i }),
    );
    fireEvent.click(trigger);

    const listbox = await waitFor(() => screen.getByRole('listbox'));
    expect(within(listbox).getByText('AMS(1)')).toBeInTheDocument();

    const a1Button = within(listbox).getByRole('button', { name: /A1/i });
    fireEvent.click(a1Button);

    expect(onUpdatePrinterConfig).toHaveBeenCalledWith(2, {
      useDefault: false,
      manualMappings: { 1: 0 },
      autoConfigured: false,
    });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
  });

  it('allows clearing a manual slot mapping from the popup footer', async () => {
    const onUpdatePrinterConfig = vi.fn();

    render(
      <PrinterSelector
        printers={mockPrinters}
        selectedPrinterIds={[1, 2]}
        onMultiSelect={() => {}}
        allowMultiple
        printerMappingResults={[
          { ...makeExternalPrinterResult(), config: { useDefault: true, manualMappings: {}, autoConfigured: false } },
          makeAmsPrinterResult({
            config: { useDefault: false, manualMappings: { 1: 0 }, autoConfigured: false },
          }),
        ]}
        filamentReqs={mockFilamentReqs}
        onAutoConfigurePrinter={() => {}}
        onUpdatePrinterConfig={onUpdatePrinterConfig}
      />,
    );

    const trigger = await waitFor(() =>
      screen.getByRole('button', { name: /^A1$/ }),
    );
    fireEvent.click(trigger);

    const listbox = await waitFor(() => screen.getByRole('listbox'));
    const clearButton = within(listbox).getByRole('button', { name: /Select slot/i });
    fireEvent.click(clearButton);

    expect(onUpdatePrinterConfig).toHaveBeenCalledWith(2, {
      useDefault: false,
      manualMappings: {},
      autoConfigured: false,
    });
  });

  it('disables slots belonging to the other nozzle in the popup on dual-nozzle printers', async () => {
    const dualNozzleReqs: { filaments: FilamentRequirement[] } = {
      filaments: [
        { slot_id: 1, type: 'PLA', color: '#FFFFFF', used_grams: 20, nozzle_id: 0 },
      ],
    };

    const dualNozzleResult = makeAmsPrinterResult({
      loadedFilaments: [
        {
          type: 'PLA',
          color: '#000000',
          colorName: 'Black',
          amsId: 0,
          trayId: 0,
          isHt: false,
          isExternal: false,
          label: 'A1',
          globalTrayId: 0,
          extruderId: 1, // Left nozzle — ineligible for nozzle_id 0
          remain: 80,
        },
        {
          type: 'PLA',
          color: '#FFFFFF',
          colorName: 'White',
          amsId: 0,
          trayId: 1,
          isHt: false,
          isExternal: false,
          label: 'A2',
          globalTrayId: 1,
          extruderId: 0, // Right nozzle — eligible
          remain: 80,
        },
      ],
    });

    render(
      <PrinterSelector
        printers={mockPrinters}
        selectedPrinterIds={[1, 2]}
        onMultiSelect={() => {}}
        allowMultiple
        printerMappingResults={[
          { ...makeExternalPrinterResult(), config: { useDefault: true, manualMappings: {}, autoConfigured: false } },
          dualNozzleResult,
        ]}
        filamentReqs={dualNozzleReqs}
        onAutoConfigurePrinter={() => {}}
        onUpdatePrinterConfig={() => {}}
      />,
    );

    const trigger = await waitFor(() =>
      screen.getByRole('button', { name: /A2/i }),
    );
    fireEvent.click(trigger);

    const listbox = await waitFor(() => screen.getByRole('listbox'));
    // A2 (right nozzle) is clickable button; A1 (left nozzle) is not a button
    expect(within(listbox).getByRole('button', { name: /A2/i })).toBeInTheDocument();
    expect(within(listbox).queryByRole('button', { name: /A1/i })).not.toBeInTheDocument();
  });
});
