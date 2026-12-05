import { useState, useMemo, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useQueryClient, useQueries } from '@tanstack/react-query';
import {
  Printer as PrinterIcon,
  Loader2,
  AlertCircle,
  AlertTriangle,
  Check,
  ChevronDown,
  RefreshCw,
  Wand2,
  Users,
} from 'lucide-react';
import { api, type PrinterStatus } from '../../api/client';
import { disambiguateColorNames, getColorName, isLightColor } from '../../utils/colors';
import { sortPrintersDefault } from '../../utils/printerSort';
import {
  effectivePreferLowest,
  filterFilamentsByNozzle,
  FTS_INLET_SIDE,
} from '../../utils/amsHelpers';
import {
  buildFilamentComparison,
  type FilamentRequirement,
} from '../../hooks/useFilamentMapping';
import { SpoolGraphic } from './SpoolGraphic';
import { useFilamentLabels } from './useFilamentLabels';
import type { PrinterSelectorProps, AssignmentMode } from './types';
import type { PrinterMappingResult, PerPrinterConfig } from '../../hooks/useMultiPrinterFilamentMapping';

interface PrinterSelectorWithMappingProps extends PrinterSelectorProps {
  /** Per-printer mapping results (only used when multiple printers selected) */
  printerMappingResults?: PrinterMappingResult[];
  /** Filament requirements for the print */
  filamentReqs?: { filaments: FilamentRequirement[] };
  /** Callback to auto-configure a printer */
  onAutoConfigurePrinter?: (printerId: number) => void;
  /** Callback to update printer config */
  onUpdatePrinterConfig?: (printerId: number, config: Partial<PerPrinterConfig>) => void;
  /** Current assignment mode */
  assignmentMode?: AssignmentMode;
  /** Handler for assignment mode change */
  onAssignmentModeChange?: (mode: AssignmentMode) => void;
  /** Selected target model (when assignmentMode is 'model') */
  targetModel?: string | null;
  /** Handler for target model change */
  onTargetModelChange?: (model: string | null) => void;
  /** Selected target location (when assignmentMode is 'model') */
  targetLocation?: string | null;
  /** Handler for target location change */
  onTargetLocationChange?: (location: string | null) => void;
  /** Suggested model from sliced file (for pre-selection) */
  slicedForModel?: string | null;
}

/** States where the printer is available to accept a new print */
const AVAILABLE_STATES = new Set(['IDLE', 'FINISH', 'FAILED']);

/**
 * Inline AMS mapping editor for a single printer.
 * Uses the same Bambu Studio visual spool cards and slot picker popup as FilamentMapping.
 */
function InlineMappingEditor({
  printerResult,
  filamentReqs,
  onUpdateConfig,
}: {
  printerResult: PrinterMappingResult;
  filamentReqs: FilamentRequirement[];
  onUpdateConfig: (config: Partial<PerPrinterConfig>) => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [selectedCardIndex, setSelectedCardIndex] = useState<number>(0);
  const [openDropdownIdx, setOpenDropdownIdx] = useState<number | null>(null);
  const cardsContainerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (cardsContainerRef.current && !cardsContainerRef.current.contains(event.target as Node)) {
        setOpenDropdownIdx(null);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const handleSlotChange = (slotId: number, value: string) => {
    if (slotId <= 0) return;

    const newMappings = { ...printerResult.config.manualMappings };
    if (value === '') {
      delete newMappings[slotId];
    } else {
      newMappings[slotId] = parseInt(value, 10);
    }

    onUpdateConfig({
      useDefault: false,
      manualMappings: newMappings,
      autoConfigured: false,
    });
  };

  const handleRefresh = async () => {
    setIsRefreshing(true);
    try {
      await api.refreshPrinterStatus(printerResult.printerId);
      await new Promise((r) => setTimeout(r, 500));
      await queryClient.refetchQueries({ queryKey: ['printerStatus', printerResult.printerId] });
    } finally {
      setIsRefreshing(false);
    }
  };

  const printerStatus = printerResult.status;
  const loadedFilaments = printerResult.loadedFilaments;
  const ftsInstalled = printerStatus?.fila_switch?.installed === true;
  const amsSwitchInlet = printerStatus?.ams_switch_inlet;
  const ftsInletForAms = (amsId: number): 'A' | 'B' | null =>
    (ftsInstalled && amsSwitchInlet?.[String(amsId)]) || null;

  const cachedSettings = queryClient.getQueryData<{ prefer_lowest_filament?: boolean }>(['settings']);
  const gatedPreferLowest = effectivePreferLowest(
    cachedSettings?.prefer_lowest_filament,
    printerStatus?.ams_filament_backup,
  );

  const filamentComparison = useMemo(
    () =>
      buildFilamentComparison(
        { filaments: filamentReqs },
        loadedFilaments,
        printerResult.config.manualMappings,
        gatedPreferLowest,
        printerResult.inventoryByTrayId,
        ftsInstalled,
      ),
    [
      filamentReqs,
      loadedFilaments,
      printerResult.config.manualMappings,
      gatedPreferLowest,
      printerResult.inventoryByTrayId,
      ftsInstalled,
    ],
  );

  const filamentLabels = useFilamentLabels(filamentReqs);
  const isDualNozzle = filamentReqs.some((f) => f.nozzle_id != null);
  const isMultiColor = filamentReqs.length > 1;
  const hasUnassignedSlots = isMultiColor && filamentComparison.some((f) => !f.loaded);
  const hasTypeMismatch = filamentComparison.some((f) => f.status === 'mismatch');

  const sameInletWarning = useMemo(() => {
    if (!ftsInstalled) return null;
    const inlets = new Set<string>();
    for (const item of filamentComparison) {
      if (!item.loaded || item.loaded.isExternal) return null;
      const inlet = ftsInletForAms(item.loaded.amsId);
      if (!inlet) return null;
      inlets.add(inlet);
    }
    if (filamentComparison.length < 2 || inlets.size !== 1) return null;
    return [...inlets][0];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ftsInstalled, amsSwitchInlet, filamentComparison]);

  const hasAms = Boolean(
    (printerStatus?.ams_exists ?? false) ||
    (printerStatus?.ams && printerStatus.ams.length > 0) ||
    loadedFilaments.some((f) => !f.isExternal),
  );

  // Bambu Studio AMS Units & Slot grid data
  const amsUnitsData = useMemo(() => {
    const amsList: Array<{
      amsId: number;
      amsName: string;
      isHt: boolean;
      slots: Array<{
        trayLabel: string;
        trayIdx: number;
        isLoaded: boolean;
        color?: string;
        type?: string;
        globalTrayId?: number;
        fullLabel: string;
      }>;
    }> = [];

    const amsUnits =
      printerStatus?.ams && printerStatus.ams.length > 0
        ? printerStatus.ams
        : Array.from(new Set(loadedFilaments.filter((f) => !f.isExternal).map((f) => f.amsId))).map(
            (id) => ({ id, tray: [] as unknown[] }),
          );

    amsUnits.forEach((unit, amsIdx) => {
      const amsId = unit.id;
      const isSnapmakerU1 = (unit as { module_type?: string }).module_type === 'snapmaker_u1';
      const amsLetter = String.fromCharCode(65 + amsId);
      const isHt = unit.tray?.length === 1;
      const slotCount = isHt ? 1 : 4;
      const slots = [];

      for (let trayIdx = 0; trayIdx < slotCount; trayIdx++) {
        const trayLabel = isSnapmakerU1 ? `E${trayIdx + 1}` : `${amsLetter}${trayIdx + 1}`;
        const loaded = loadedFilaments.find(
          (f) => !f.isExternal && f.amsId === amsId && f.trayId === trayIdx,
        );
        if (loaded) {
          const remainingWeight = printerResult.inventoryByTrayId?.get(loaded.globalTrayId);
          const remainingLabel = remainingWeight != null ? ` - ${remainingWeight}g` : '';
          const ftsInlet = ftsInletForAms(loaded.amsId);
          const ftsBadge = ftsInlet == null ? '' : ` [${FTS_INLET_SIDE[ftsInlet]}]`;

          slots.push({
            trayLabel: loaded.label,
            trayIdx,
            isLoaded: true,
            color: loaded.color,
            type: (loaded.type || '').replace(/^Generic\s+/i, ''),
            globalTrayId: loaded.globalTrayId,
            fullLabel: `${loaded.label}: ${loaded.spoolName || loaded.traySubBrands || loaded.type} (${loaded.colorName})${remainingLabel}${ftsBadge}`,
          });
        } else {
          slots.push({
            trayLabel,
            trayIdx,
            isLoaded: false,
            type: '-',
            fullLabel: `${trayLabel}: Empty`,
          });
        }
      }

      amsList.push({
        amsId,
        amsName: isSnapmakerU1
          ? (unit as { name?: string }).name || 'Extruders'
          : isHt
          ? `AMS-HT(${amsIdx + 1})`
          : `AMS(${amsIdx + 1})`,
        isHt,
        slots,
      });
    });

    return amsList;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [printerStatus?.ams, loadedFilaments, printerResult.inventoryByTrayId, ftsInstalled, amsSwitchInlet]);

  const externalSlotsData = useMemo(() => {
    const extFilaments = loadedFilaments.filter((f) => f.isExternal);
    const vtTrays = printerStatus?.vt_tray ?? [];

    if (hasAms) {
      if (extFilaments.length === 0) return null;
      return {
        groupName: 'Ext',
        slots: extFilaments.map((loaded, i) => {
          const trayLabel = extFilaments.length > 1 ? `Ext ${i + 1}` : 'Ext';
          const remainingWeight = printerResult.inventoryByTrayId?.get(loaded.globalTrayId);
          const remainingLabel = remainingWeight != null ? ` - ${remainingWeight}g` : '';
          return {
            trayLabel: loaded.label || trayLabel,
            trayIdx: i,
            isLoaded: true,
            color: loaded.color,
            type: (loaded.type || '').replace(/^Generic\s+/i, ''),
            globalTrayId: loaded.globalTrayId,
            fullLabel: `${loaded.label || trayLabel}: ${loaded.spoolName || loaded.traySubBrands || loaded.type} (${loaded.colorName})${remainingLabel}`,
          };
        }),
      };
    }

    if (extFilaments.length === 0 && vtTrays.length === 0) return null;

    const count = Math.max(extFilaments.length, vtTrays.length, 1);
    const slots = [];

    for (let i = 0; i < count; i++) {
      const loaded =
        extFilaments[i] ||
        (vtTrays[i] ? loadedFilaments.find((f) => f.trayId === vtTrays[i].id) : undefined);
      const trayLabel = count > 1 ? `Ext ${i + 1}` : 'Ext';

      if (loaded) {
        const remainingWeight = printerResult.inventoryByTrayId?.get(loaded.globalTrayId);
        const remainingLabel = remainingWeight != null ? ` - ${remainingWeight}g` : '';
        slots.push({
          trayLabel: loaded.label || trayLabel,
          trayIdx: i,
          isLoaded: true,
          color: loaded.color,
          type: (loaded.type || '').replace(/^Generic\s+/i, ''),
          globalTrayId: loaded.globalTrayId,
          fullLabel: `${loaded.label || trayLabel}: ${loaded.spoolName || loaded.traySubBrands || loaded.type} (${loaded.colorName})${remainingLabel}`,
        });
      } else {
        slots.push({
          trayLabel,
          trayIdx: i,
          isLoaded: false,
          type: '-',
          fullLabel: `${trayLabel}: Empty`,
        });
      }
    }

    return {
      groupName: 'Ext',
      slots,
    };
  }, [hasAms, loadedFilaments, printerStatus?.vt_tray, printerResult.inventoryByTrayId]);

  return (
    <div className="mt-2 bg-bambu-dark rounded-lg p-3 space-y-2">
      <div className="flex items-center justify-between mb-2">
        <span className="text-xs text-bambu-gray">{t('printModal.clickToChangeSlot')}</span>
        <button
          type="button"
          onClick={handleRefresh}
          className="flex items-center gap-1 px-2 py-0.5 text-xs rounded border border-bambu-gray/30 hover:border-bambu-gray hover:bg-bambu-dark-tertiary transition-colors text-bambu-gray hover:text-white"
          disabled={isRefreshing}
        >
          <RefreshCw className={`w-3 h-3 ${isRefreshing ? 'animate-spin' : ''}`} />
          <span>{t('printModal.reRead')}</span>
        </button>
      </div>

      {sameInletWarning && (
        <div className="flex items-start gap-1.5 rounded border border-yellow-500/40 bg-yellow-500/10 px-2 py-1.5 text-xs text-yellow-700 dark:text-yellow-400">
          <AlertTriangle className="w-3 h-3 mt-0.5 shrink-0" />
          <span>{t('printModal.ftsSameInletHint', { inlet: sameInletWarning })}</span>
        </div>
      )}

      {/* Bambu Studio Visual Filament Spool Cards */}
      <div
        ref={cardsContainerRef}
        className="flex flex-wrap gap-2 sm:gap-2.5 p-2.5 bg-bambu-dark-secondary/40 rounded-lg border border-bambu-dark-tertiary/60 relative"
      >
        {filamentComparison.map((item, idx) => {
          const slotId = item.slot_id ?? 0;
          const { resolvedName, colorLabel } = filamentLabels[idx] ?? {
            resolvedName: item.type,
            colorLabel: getColorName(item.color),
          };
          const [requiredColorLabel, loadedColorLabel] = disambiguateColorNames(
            { name: colorLabel, hex: item.color },
            { name: item.loaded?.colorName, hex: item.loaded?.color },
          );
          const isSelected = selectedCardIndex === idx;
          const isDropdownOpen = openDropdownIdx === idx;
          const loadedLabel = item.loaded?.label ?? '--';
          const displayType = (item.type || resolvedName || '').replace(/^Generic\s+/i, '');
          const eligibleFilaments = filterFilamentsByNozzle(loadedFilaments, item.nozzle_id);
          const eligibleTrayIds = new Set(eligibleFilaments.map((f) => f.globalTrayId));

          return (
            <div
              key={idx}
              className={`relative flex flex-col rounded-lg overflow-visible text-left transition-all duration-150 w-24 shrink-0 border ${
                isDropdownOpen ? 'z-30' : ''
              } ${
                isSelected || isDropdownOpen
                  ? 'border-2 border-bambu-green ring-1 ring-bambu-green/40 shadow-md shadow-bambu-green/20'
                  : item.status === 'type_only'
                  ? 'border border-yellow-500/70 hover:border-yellow-400'
                  : item.status === 'mismatch'
                  ? 'border border-orange-500/70 hover:border-orange-400'
                  : 'border border-bambu-gray/40 hover:border-bambu-gray'
              }`}
            >
              {/* Status mismatch alert badge */}
              {item.status === 'type_only' ? (
                <span
                  title={
                    requiredColorLabel && loadedColorLabel
                      ? t('printModal.sameTypeDifferentColorDetail', {
                          required: requiredColorLabel,
                          loaded: loadedColorLabel,
                        })
                      : t('printModal.sameTypeDifferentColor')
                  }
                  className="absolute -top-1.5 -right-1.5 z-20 bg-yellow-500 text-black rounded-full p-0.5 shadow"
                >
                  <AlertTriangle className="w-3 h-3" />
                </span>
              ) : item.status === 'mismatch' ? (
                <span
                  title={t('printModal.filamentTypeNotLoaded')}
                  className="absolute -top-1.5 -right-1.5 z-20 bg-orange-500 text-white rounded-full p-0.5 shadow"
                >
                  <AlertTriangle className="w-3 h-3" />
                </span>
              ) : null}

              {/* Top Header: Sliced Filament Color & Material Type */}
              <div
                onClick={() => {
                  setSelectedCardIndex(idx);
                  setOpenDropdownIdx(isDropdownOpen ? null : idx);
                }}
                className="h-7 px-1.5 flex items-center justify-between gap-1 font-bold text-xs uppercase tracking-wider w-full rounded-t-[6px] cursor-pointer select-none"
                style={{
                  backgroundColor: item.color,
                  color: isLightColor(item.color) ? '#111827' : '#ffffff',
                }}
                title={t('printModal.requiredTooltip', { name: resolvedName, color: requiredColorLabel })}
              >
                {isDualNozzle && item.nozzle_id != null ? (
                  <span
                    className="inline-flex items-center justify-center w-3.5 h-3.5 rounded text-[8px] font-bold leading-none bg-black/30 text-white shrink-0"
                    title={
                      item.nozzle_id === 1
                        ? t('printModal.leftNozzleTooltip')
                        : t('printModal.rightNozzleTooltip')
                    }
                  >
                    {item.nozzle_id === 1 ? t('printModal.leftNozzle') : t('printModal.rightNozzle')}
                  </span>
                ) : null}

                <span className="shrink-0 px-1 py-0.5 rounded text-[9px] font-black bg-black/30 text-white/90 leading-none">
                  T{item.slot_id}
                </span>

                <span className="truncate min-w-0 flex-1 text-center" title={resolvedName}>
                  {displayType}
                </span>
              </div>

              {/* Bottom: Loaded Physical Spool Graphic & Slot Selector Trigger */}
              <button
                type="button"
                onClick={() => {
                  setSelectedCardIndex(idx);
                  setOpenDropdownIdx(isDropdownOpen ? null : idx);
                }}
                className="bg-[#222429] hover:bg-[#2a2d33] px-1.5 py-1 flex items-center justify-between gap-1 w-full h-9 rounded-b-[6px] transition-colors cursor-pointer focus:outline-none"
                title={`${resolvedName} (${item.used_grams}g) → ${
                  item.loaded
                    ? `${item.loaded.label}: ${item.loaded.spoolName || item.loaded.traySubBrands || item.loaded.type}`
                    : t('printModal.selectSlot')
                }`}
              >
                <SpoolGraphic
                  color={item.loaded?.color}
                  isEmpty={!item.loaded}
                  className="w-7 h-5 shrink-0"
                />
                <div className="flex items-center gap-0.5 text-xs sm:text-sm font-bold text-white min-w-0">
                  <span className="truncate">{loadedLabel}</span>
                  <ChevronDown
                    className={`w-3 h-3 text-bambu-gray shrink-0 transition-transform ${
                      isDropdownOpen ? 'rotate-180' : ''
                    }`}
                  />
                </div>
              </button>

              {/* Accessible select for forms & screen readers */}
              <select
                value={item.loaded?.globalTrayId ?? ''}
                onChange={(e) => handleSlotChange(slotId, e.target.value)}
                onClick={() => setOpenDropdownIdx(isDropdownOpen ? null : idx)}
                aria-label={`Slot mapping for ${resolvedName}`}
                className="sr-only"
                tabIndex={-1}
              >
                <option value="">-- {t('printModal.selectSlot')} --</option>
                {eligibleFilaments.map((f) => {
                  const remainingWeight = printerResult.inventoryByTrayId?.get(f.globalTrayId);
                  const remainingLabel =
                    remainingWeight != null
                      ? t('printModal.slotRemainingShort', {
                          grams: remainingWeight,
                          defaultValue: ` - ${remainingWeight}g left`,
                        })
                      : '';
                  const ftsInlet = ftsInletForAms(f.amsId);
                  const ftsBadge = ftsInlet == null ? '' : ` [${FTS_INLET_SIDE[ftsInlet]}]`;
                  return (
                    <option key={f.globalTrayId} value={f.globalTrayId}>
                      {f.label}: {f.spoolName || f.traySubBrands || f.type} ({f.colorName})
                      {remainingLabel}
                      {ftsBadge}
                    </option>
                  );
                })}
              </select>

              {/* Bambu Studio Slot Selection Popup */}
              {isDropdownOpen && (
                <div
                  role="listbox"
                  className={`absolute top-full ${
                    idx > 1 ? 'right-0' : 'left-0'
                  } mt-1.5 z-50 w-72 sm:w-80 bg-[#1e2024] border border-[#333740] rounded-lg shadow-2xl p-2.5 text-white space-y-2`}
                  onClick={(e) => e.stopPropagation()}
                >
                  {/* Popup Header */}
                  <div className="flex items-center justify-between border-b border-[#2d3036] pb-1.5 text-xs font-bold text-white/90">
                    <span>{t('printModal.selectSlot')}</span>
                    <span
                      className="text-[10px] text-bambu-gray font-normal truncate max-w-[150px]"
                      title={resolvedName}
                    >
                      {resolvedName} ({item.used_grams}g)
                    </span>
                  </div>

                  {/* AMS Unit Groups */}
                  {amsUnitsData.length > 0 && (
                    <div className="space-y-2">
                      <div className="text-[10px] font-bold text-bambu-gray uppercase tracking-wider">
                        {t('printModal.ams', 'AMS')}
                      </div>

                      {amsUnitsData.map((unit) => (
                        <div
                          key={unit.amsId}
                          className="bg-[#141619] rounded-md border border-[#2a2d33] overflow-hidden shadow-inner"
                        >
                          <div className="grid grid-cols-4 gap-1.5 p-1.5">
                            {unit.slots.map((slot) => {
                              const isCurrent =
                                slot.isLoaded && item.loaded?.globalTrayId === slot.globalTrayId;
                              const isEligible =
                                slot.isLoaded &&
                                slot.globalTrayId != null &&
                                eligibleTrayIds.has(slot.globalTrayId);
                              const isLight = slot.color ? isLightColor(slot.color) : false;

                              if (slot.isLoaded && isEligible) {
                                return (
                                  <button
                                    key={slot.trayLabel}
                                    type="button"
                                    onClick={() => {
                                      handleSlotChange(slotId, String(slot.globalTrayId));
                                      setOpenDropdownIdx(null);
                                    }}
                                    title={slot.fullLabel}
                                    className={`relative flex flex-col items-center justify-center h-14 sm:h-16 rounded transition-all cursor-pointer select-none font-bold ${
                                      isCurrent
                                        ? 'ring-2 ring-white ring-offset-1 ring-offset-[#141619] shadow-lg scale-[1.02]'
                                        : 'hover:brightness-110 active:scale-95'
                                    }`}
                                    style={{
                                      backgroundColor: slot.color,
                                      color: isLight ? '#111827' : '#ffffff',
                                    }}
                                  >
                                    <div className="w-full h-1 absolute top-0 left-0 rounded-t opacity-40 bg-white" />
                                    {isCurrent && (
                                      <span className="absolute top-0.5 right-0.5 leading-none drop-shadow">
                                        <Check className="w-3.5 h-3.5" strokeWidth={3} />
                                      </span>
                                    )}
                                    <span className="text-xs sm:text-sm font-extrabold leading-tight">
                                      {slot.trayLabel}
                                    </span>
                                    <span className="text-[10px] sm:text-[11px] font-bold uppercase tracking-wide leading-tight opacity-90 truncate max-w-[90%]">
                                      {slot.type}
                                    </span>
                                    <span className="sr-only">{slot.fullLabel}</span>
                                  </button>
                                );
                              }

                              // Empty / Unloaded or Incompatible Nozzle Slot
                              return (
                                <div
                                  key={slot.trayLabel}
                                  title={slot.fullLabel}
                                  className="relative flex flex-col items-center justify-center h-14 sm:h-16 rounded bg-[#222429] text-[#6b7280] font-bold select-none cursor-not-allowed opacity-50"
                                >
                                  <span className="text-xs sm:text-sm font-extrabold leading-tight">
                                    {slot.trayLabel}
                                  </span>
                                  <span className="text-[10px] sm:text-[11px] font-bold leading-tight truncate max-w-[90%]">
                                    {slot.isLoaded ? slot.type : '-'}
                                  </span>
                                </div>
                              );
                            })}
                          </div>

                          <div className="bg-[#2d3036] text-[#9ca3af] text-[10px] sm:text-[11px] font-bold text-center py-0.5 tracking-wider uppercase">
                            {unit.amsName}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}

                  {/* External Spool Group */}
                  {externalSlotsData && (
                    <div className="space-y-1.5 pt-1">
                      <div className="text-[10px] font-bold text-bambu-gray uppercase tracking-wider">
                        {externalSlotsData.groupName}
                      </div>
                      <div className="bg-[#141619] rounded-md border border-[#2a2d33] overflow-hidden shadow-inner">
                        <div className="grid grid-cols-4 gap-1.5 p-1.5">
                          {externalSlotsData.slots.map((slot) => {
                            const isCurrent =
                              slot.isLoaded && item.loaded?.globalTrayId === slot.globalTrayId;
                            const isEligible =
                              slot.isLoaded &&
                              slot.globalTrayId != null &&
                              eligibleTrayIds.has(slot.globalTrayId);
                            const isLight = slot.color ? isLightColor(slot.color) : false;

                            if (slot.isLoaded && isEligible) {
                              return (
                                <button
                                  key={slot.trayLabel}
                                  type="button"
                                  onClick={() => {
                                    handleSlotChange(slotId, String(slot.globalTrayId));
                                    setOpenDropdownIdx(null);
                                  }}
                                  title={slot.fullLabel}
                                  className={`relative flex flex-col items-center justify-center h-14 sm:h-16 rounded transition-all cursor-pointer select-none font-bold ${
                                    isCurrent
                                      ? 'ring-2 ring-white ring-offset-1 ring-offset-[#141619] shadow-lg scale-[1.02]'
                                      : 'hover:brightness-110 active:scale-95'
                                  }`}
                                  style={{
                                    backgroundColor: slot.color,
                                    color: isLight ? '#111827' : '#ffffff',
                                  }}
                                >
                                  {isCurrent && (
                                    <span className="absolute top-0.5 right-0.5 leading-none drop-shadow">
                                      <Check className="w-3.5 h-3.5" strokeWidth={3} />
                                    </span>
                                  )}
                                  <span className="text-xs sm:text-sm font-extrabold leading-tight">
                                    {slot.trayLabel}
                                  </span>
                                  <span className="text-[10px] sm:text-[11px] font-bold uppercase tracking-wide leading-tight opacity-90 truncate max-w-[90%]">
                                    {slot.type}
                                  </span>
                                </button>
                              );
                            }

                            return (
                              <div
                                key={slot.trayLabel}
                                title={slot.fullLabel}
                                className="relative flex flex-col items-center justify-center h-14 sm:h-16 rounded bg-[#222429] text-[#6b7280] font-bold select-none cursor-not-allowed opacity-50"
                              >
                                <span className="text-xs sm:text-sm font-extrabold leading-tight">
                                  {slot.trayLabel}
                                </span>
                                <span className="text-[10px] sm:text-[11px] font-bold leading-tight truncate max-w-[90%]">
                                  {slot.isLoaded ? slot.type : '-'}
                                </span>
                              </div>
                            );
                          })}
                        </div>
                        <div className="bg-[#2d3036] text-[#9ca3af] text-[10px] sm:text-[11px] font-bold text-center py-0.5 tracking-wider uppercase">
                          {externalSlotsData.groupName}
                        </div>
                      </div>
                    </div>
                  )}

                  {/* Clear / Unselect Slot Button */}
                  <div className="pt-1.5 border-t border-[#2d3036] flex items-center justify-between">
                    <button
                      type="button"
                      onClick={() => {
                        handleSlotChange(slotId, '');
                        setOpenDropdownIdx(null);
                      }}
                      className="text-[11px] text-bambu-gray hover:text-white px-2 py-0.5 rounded hover:bg-[#2a2d33] transition-colors"
                    >
                      -- {t('printModal.selectSlot')} --
                    </button>
                  </div>
                </div>
              )}
            </div>
          );
        })}
      </div>

      {hasUnassignedSlots ? (
        <p className="text-xs text-red-500 dark:text-red-400 mt-2">
          {t(
            'printModal.unassignedMultiColorSlotsWarning',
            'All required colors must be assigned to a slot before printing.',
          )}
        </p>
      ) : hasTypeMismatch ? (
        <p className="text-xs text-orange-700 dark:text-orange-400 mt-2">
          {t('printModal.requiredTypeNotInPrinter')}
        </p>
      ) : null}
    </div>
  );
}

/**
 * Printer selection component with grid-based UI.
 * Supports single or multi-select modes.
 * When multiple printers are selected, shows per-printer mapping overrides.
 */
export function PrinterSelector({
  printers,
  selectedPrinterIds,
  onMultiSelect,
  isLoading = false,
  allowMultiple = false,
  showInactive = false,
  disableBusy = false,
  printerMappingResults,
  filamentReqs,
  onAutoConfigurePrinter,
  onUpdatePrinterConfig,
  assignmentMode = 'printer',
  onAssignmentModeChange,
  targetModel,
  onTargetModelChange,
  targetLocation,
  onTargetLocationChange,
  slicedForModel,
}: PrinterSelectorWithMappingProps) {
  // State for showing all printers vs only matching model
  const [showAllPrinters, setShowAllPrinters] = useState(false);

  // Filter printers based on showInactive flag and order by default (Bambu first, model, name)
  const activePrinters = useMemo(() => {
    const list = showInactive ? printers : printers.filter((p) => p.is_active);
    return sortPrintersDefault(list);
  }, [printers, showInactive]);

  // Reuse the live WebSocket-populated ['printerStatus', id] cache
  const statusQueries = useQueries({
    queries: activePrinters.map((printer) => ({
      queryKey: ['printerStatus', printer.id],
      queryFn: () => api.getPrinterStatus(printer.id),
      staleTime: 30 * 1000,
    })),
  });

  // Build a map of printer ID -> status for quick lookup
  const printerStatusMap = useMemo(() => {
    const map = new Map<number, PrinterStatus>();
    activePrinters.forEach((printer, idx) => {
      const query = statusQueries[idx];
      if (query?.data) {
        map.set(printer.id, query.data);
      }
    });
    return map;
  }, [activePrinters, statusQueries]);

  const isPrinterBusy = (printerId: number): boolean => {
    const status = printerStatusMap.get(printerId);
    if (!status) return false; // Unknown state — don't block
    if (!status.connected) return true;
    return !AVAILABLE_STATES.has(status.state ?? '');
  };

  const getPrinterStateLabel = (printerId: number): string | null => {
    const status = printerStatusMap.get(printerId);
    if (!status) return null;
    if (!status.connected) return 'Offline';
    const state = status.state;
    if (!state) return null;
    if (state === 'RUNNING') return status.stg_cur_name || 'Printing';
    if (state === 'PREPARE') return 'Preparing';
    if (state === 'PAUSE') return 'Paused';
    if (state === 'IDLE') return 'Idle';
    if (state === 'FINISH') return 'Finished';
    if (state === 'FAILED') return 'Failed';
    return state;
  };

  // Filter by sliced model (only in printer mode, when slicedForModel is set)
  const displayPrinters = useMemo(() => {
    let list: typeof activePrinters;
    if (assignmentMode !== 'printer' || !slicedForModel || showAllPrinters) {
      list = activePrinters;
    } else {
      // Filter to only show printers matching the sliced model
      const matching = activePrinters.filter((p) => p.model === slicedForModel);
      // If no matching printers, show all
      list = matching.length > 0 ? matching : activePrinters;
    }
    return sortPrintersDefault(list);
  }, [activePrinters, assignmentMode, slicedForModel, showAllPrinters]);

  // Check if there are hidden printers due to model filtering
  const hiddenPrinterCount = activePrinters.length - displayPrinters.length;

  // Get unique models from available printers (for model-based assignment)
  const uniqueModels = useMemo(() => {
    const models = activePrinters
      .map(p => p.model)
      .filter((m): m is string => Boolean(m));
    return [...new Set(models)].sort();
  }, [activePrinters]);

  // Get unique locations for the selected target model (for location filtering)
  const uniqueLocations = useMemo(() => {
    if (!targetModel) return [];
    const locations = activePrinters
      .filter(p => p.model === targetModel && p.location)
      .map(p => p.location)
      .filter((l): l is string => Boolean(l));
    return [...new Set(locations)].sort();
  }, [activePrinters, targetModel]);

  // Check if model-based assignment is available (need callbacks and multiple printers of same model)
  const modelAssignmentAvailable = onAssignmentModeChange && onTargetModelChange && uniqueModels.length > 0;

  const showMappingOptions = allowMultiple &&
    selectedPrinterIds.length > 1 &&
    printerMappingResults &&
    filamentReqs?.filaments &&
    filamentReqs.filaments.length > 0 &&
    onAutoConfigurePrinter &&
    onUpdatePrinterConfig;

  if (isLoading) {
    return (
      <div className="flex justify-center py-8">
        <Loader2 className="w-6 h-6 text-bambu-green animate-spin" />
      </div>
    );
  }

  if (displayPrinters.length === 0) {
    return (
      <div className="flex items-center gap-2 text-red-400 text-sm mb-4">
        <AlertCircle className="w-4 h-4" />
        No {showInactive ? '' : 'active '}printers available
      </div>
    );
  }

  const handlePrinterClick = (printerId: number) => {
    if (disableBusy && isPrinterBusy(printerId)) return;

    if (allowMultiple) {
      if (selectedPrinterIds.includes(printerId)) {
        onMultiSelect(selectedPrinterIds.filter((id) => id !== printerId));
      } else {
        onMultiSelect([...selectedPrinterIds, printerId]);
      }
    } else {
      onMultiSelect([printerId]);
    }
  };

  const handleSelectAll = () => {
    const selectable = disableBusy
      ? displayPrinters.filter((p) => !isPrinterBusy(p.id))
      : displayPrinters;
    onMultiSelect(selectable.map((p) => p.id));
  };

  const handleDeselectAll = () => {
    onMultiSelect([]);
  };

  const handleOverrideToggle = (printerId: number, enabled: boolean, e: React.MouseEvent) => {
    e.stopPropagation();
    if (!onAutoConfigurePrinter || !onUpdatePrinterConfig) return;

    if (enabled) {
      onAutoConfigurePrinter(printerId);
    } else {
      onUpdatePrinterConfig(printerId, {
        useDefault: true,
        manualMappings: {},
        autoConfigured: false,
      });
    }
  };

  const isSelected = (printerId: number) => selectedPrinterIds.includes(printerId);
  const selectedCount = selectedPrinterIds.length;

  const getPrinterMappingResult = (printerId: number) => {
    return printerMappingResults?.find((r) => r.printerId === printerId);
  };

  return (
    <div className="space-y-2 mb-6">
      {/* Assignment mode toggle (model vs specific printer) */}
      {modelAssignmentAvailable && (
        <div className="flex gap-2 mb-4">
          <button
            type="button"
            onClick={() => {
              onAssignmentModeChange!('printer');
              onTargetModelChange!(null);
            }}
            className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-lg border transition-colors ${
              assignmentMode === 'printer'
                ? 'border-bambu-green bg-bambu-green/10 text-white'
                : 'border-bambu-dark-tertiary bg-bambu-dark text-bambu-gray hover:border-bambu-gray'
            }`}
          >
            <PrinterIcon className="w-4 h-4" />
            <span className="text-sm">Specific Printer</span>
          </button>
          <button
            type="button"
            onClick={() => {
              onAssignmentModeChange!('model');
              onMultiSelect([]);
              // Pre-select the sliced-for model if available, otherwise first model
              const defaultModel = slicedForModel && uniqueModels.includes(slicedForModel)
                ? slicedForModel
                : uniqueModels[0];
              onTargetModelChange!(defaultModel);
            }}
            className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-lg border transition-colors ${
              assignmentMode === 'model'
                ? 'border-bambu-green bg-bambu-green/10 text-white'
                : 'border-bambu-dark-tertiary bg-bambu-dark text-bambu-gray hover:border-bambu-gray'
            }`}
          >
            <Users className="w-4 h-4" />
            <span className="text-sm">Any {slicedForModel || 'Model'}</span>
          </button>
        </div>
      )}

      {/* Model selection and location filter (when in model mode) */}
      {assignmentMode === 'model' && modelAssignmentAvailable && (
        <div className="space-y-3 mb-4">
          {/* Model selector — only show when sliced model is unknown */}
          {!slicedForModel && (
            <div>
              <label className="block text-xs text-bambu-gray mb-1">Target Model</label>
              <select
                value={targetModel || ''}
                onChange={(e) => {
                  onTargetModelChange!(e.target.value || null);
                  // Clear location when model changes
                  if (onTargetLocationChange) {
                    onTargetLocationChange(null);
                  }
                }}
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
              >
                <option value="">Select a model...</option>
                {uniqueModels.map((model) => (
                  <option key={model} value={model}>
                    {model}
                  </option>
                ))}
              </select>
            </div>
          )}

          {/* Location filter (only show when target model is selected and locations exist) */}
          {targetModel && uniqueLocations.length > 0 && onTargetLocationChange && (
            <div>
              <label className="block text-xs text-bambu-gray mb-1">Location Filter (optional)</label>
              <select
                value={targetLocation || ''}
                onChange={(e) => onTargetLocationChange(e.target.value || null)}
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none text-sm"
              >
                <option value="">Any location</option>
                {uniqueLocations.map((location) => (
                  <option key={location} value={location}>
                    {location}
                  </option>
                ))}
              </select>
            </div>
          )}

          {/* Info text */}
          {targetModel && (
            <p className="text-xs text-bambu-gray">
              Scheduler will assign to first available idle {targetModel} printer
              {targetLocation ? ` in ${targetLocation}` : ''}
            </p>
          )}
        </div>
      )}

      {/* Multi-select header (only in printer mode) */}
      {assignmentMode === 'printer' && allowMultiple && displayPrinters.length > 1 && (
        <div className="flex items-center justify-between text-xs text-bambu-gray mb-2">
          <span>
            {selectedCount === 0
              ? 'Select printers'
              : `${selectedCount} printer${selectedCount !== 1 ? 's' : ''} selected`}
          </span>
          <div className="flex gap-2">
            {selectedCount < displayPrinters.length && (
              <button
                type="button"
                onClick={handleSelectAll}
                className="text-bambu-green hover:text-bambu-green/80 transition-colors"
              >
                Select all
              </button>
            )}
            {selectedCount > 0 && (
              <button
                type="button"
                onClick={handleDeselectAll}
                className="text-bambu-gray hover:text-white transition-colors"
              >
                Clear
              </button>
            )}
          </div>
        </div>
      )}

      {/* Printer list (only in printer mode) */}
      {assignmentMode === 'printer' && displayPrinters.map((printer) => {
        const selected = isSelected(printer.id);
        const mappingResult = getPrinterMappingResult(printer.id);
        const hasOverride = mappingResult && !mappingResult.config.useDefault;
        const busy = isPrinterBusy(printer.id);
        const disabled = disableBusy && busy;
        const stateLabel = getPrinterStateLabel(printer.id);

        return (
          <div key={printer.id}>
            {/* Printer selection button */}
            <button
              type="button"
              onClick={() => handlePrinterClick(printer.id)}
              disabled={disabled}
              className={`w-full flex items-center gap-3 p-3 rounded-lg border transition-colors ${
                disabled
                  ? 'border-bambu-dark-tertiary bg-bambu-dark opacity-50 cursor-not-allowed'
                  : selected
                  ? 'border-bambu-green bg-bambu-green/10'
                  : 'border-bambu-dark-tertiary bg-bambu-dark hover:border-bambu-gray'
              } ${!printer.is_active ? 'opacity-60' : ''}`}
            >
              <div
                className={`p-2 rounded-lg ${
                  disabled ? 'bg-bambu-dark-tertiary' : selected ? 'bg-bambu-green/20' : 'bg-bambu-dark-tertiary'
                }`}
              >
                <PrinterIcon
                  className={`w-5 h-5 ${
                    disabled ? 'text-bambu-gray/50' : selected ? 'text-bambu-green' : 'text-bambu-gray'
                  }`}
                />
              </div>
              <div className="text-left flex-1">
                <p className={`font-medium ${disabled ? 'text-bambu-gray' : 'text-white'}`}>
                  {printer.name}
                  {!printer.is_active && <span className="text-bambu-gray text-xs ml-2">(inactive)</span>}
                </p>
                <p className="text-xs text-bambu-gray">
                  {printer.model || 'Unknown model'} • {printer.ip_address}
                </p>
              </div>
              {stateLabel && (
                <span className={`text-xs px-2 py-0.5 rounded-full ${
                  busy
                    ? 'bg-yellow-500/20 text-yellow-400'
                    : 'bg-bambu-green/20 text-bambu-green'
                }`}>
                  {stateLabel}
                </span>
              )}
              {allowMultiple && (
                <div
                  className={`w-5 h-5 rounded border-2 flex items-center justify-center transition-colors ${
                    disabled
                      ? 'border-bambu-gray/30'
                      : selected
                      ? 'bg-bambu-green border-bambu-green'
                      : 'border-bambu-gray/50'
                  }`}
                >
                  {selected && <Check className="w-3 h-3 text-white" />}
                </div>
              )}
            </button>

            {/* Per-printer override checkbox + mapping (only when selected and multi-printer) */}
            {selected && showMappingOptions && mappingResult && (
              <div className="ml-4 mt-2 mb-3">
                {/* Override checkbox row */}
                <div className="flex items-center gap-2">
                  <label
                    className="flex items-center gap-2 cursor-pointer"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <input
                      type="checkbox"
                      checked={hasOverride}
                      onChange={(e) => handleOverrideToggle(printer.id, e.target.checked, e as unknown as React.MouseEvent)}
                      className="w-3.5 h-3.5 rounded border-bambu-gray/30 bg-bambu-dark-secondary text-bambu-green focus:ring-bambu-green focus:ring-offset-0"
                    />
                    <span className="text-xs text-bambu-gray">Custom mapping</span>
                  </label>

                  {/* Match status indicator */}
                  <span className={`text-xs ml-2 ${
                    mappingResult.matchStatus === 'full'
                      ? 'text-bambu-green'
                      : mappingResult.matchStatus === 'partial'
                      ? 'text-yellow-400'
                      : 'text-orange-400'
                  }`}>
                    ({mappingResult.exactMatches}/{mappingResult.totalSlots} matched)
                  </span>

                  {/* Loading indicator */}
                  {mappingResult.isLoading && (
                    <RefreshCw className="w-3 h-3 text-bambu-gray animate-spin" />
                  )}

                  {/* Auto-configure button (when override is enabled) */}
                  {hasOverride && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        onAutoConfigurePrinter!(printer.id);
                      }}
                      className="ml-auto flex items-center gap-1 px-2 py-0.5 text-xs rounded border border-bambu-gray/30 hover:border-bambu-gray hover:bg-bambu-dark-tertiary transition-colors text-bambu-gray hover:text-white"
                    >
                      <Wand2 className="w-3 h-3" />
                      Auto
                    </button>
                  )}
                </div>

                {/* Inline mapping editor (shown when override is checked) */}
                {hasOverride && (
                  <InlineMappingEditor
                    printerResult={mappingResult}
                    filamentReqs={filamentReqs!.filaments}
                    onUpdateConfig={(config) => onUpdatePrinterConfig!(printer.id, config)}
                  />
                )}
              </div>
            )}
          </div>
        );
      })}

      {/* Show hidden printers toggle */}
      {assignmentMode === 'printer' && hiddenPrinterCount > 0 && !showAllPrinters && (
        <button
          type="button"
          onClick={() => setShowAllPrinters(true)}
          className="text-xs text-bambu-gray hover:text-white transition-colors mt-2 flex items-center gap-1"
        >
          <AlertTriangle className="w-3 h-3 text-yellow-400" />
          {hiddenPrinterCount} other printer{hiddenPrinterCount > 1 ? 's' : ''} hidden (different model) —
          <span className="underline">show all</span>
        </button>
      )}

      {/* Show matching only toggle */}
      {assignmentMode === 'printer' && showAllPrinters && slicedForModel && (
        <button
          type="button"
          onClick={() => setShowAllPrinters(false)}
          className="text-xs text-bambu-gray hover:text-white transition-colors mt-2"
        >
          <span className="underline">Show only {slicedForModel} printers</span>
        </button>
      )}

      {/* Warning when no printer selected (only in printer mode) */}
      {assignmentMode === 'printer' && selectedCount === 0 && (
        <p className="text-xs text-orange-400 mt-1 flex items-center gap-1">
          <AlertCircle className="w-3 h-3" />
          Select at least one printer
        </p>
      )}

      {/* Warning when no model selected (only in model mode) */}
      {assignmentMode === 'model' && !targetModel && (
        <p className="text-xs text-orange-400 mt-1 flex items-center gap-1">
          <AlertCircle className="w-3 h-3" />
          Select a target printer model
        </p>
      )}
    </div>
  );
}
