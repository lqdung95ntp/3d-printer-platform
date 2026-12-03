import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
	X,
	KeyRound,
	ExternalLink,
	CheckCircle2,
	AlertCircle,
	RefreshCw,
	Unlink,
} from "lucide-react";
import {
	activateSwapKit,
	deactivateSwapKit,
	fetchSwapKitModels,
	type SwapKitInfo,
	type SwapKitModelOption,
} from "../api/beePro";
import { useToast } from "../contexts/ToastContext";

interface KitActivationModalProps {
	isOpen: boolean;
	onClose: () => void;
	printerId: number;
	printerName: string;
	currentKit?: SwapKitInfo | null;
	onSuccess?: () => void;
}

function formatKitModelLabel(option: SwapKitModelOption): string {
	const name = (option.name || "").trim();
	const code = (option.model_code || "").trim();
	if (!name || name.toUpperCase() === code.toUpperCase()) {
		return code;
	}
	return `${name} (${code})`;
}

export function KitActivationModal({
	isOpen,
	onClose,
	printerId,
	printerName,
	currentKit,
	onSuccess,
}: KitActivationModalProps) {
	const { t } = useTranslation();
	const { showToast } = useToast();
	const [kitKeyInput, setKitKeyInput] = useState("");
	const [selectedModel, setSelectedModel] = useState<string>("");
	const [isSubmitting, setIsSubmitting] = useState(false);
	const [errorMsg, setErrorMsg] = useState("");

	const {
		data: kitModelsData,
		isLoading: isLoadingModels,
		isFetching: isFetchingModels,
		refetch: refetchModels,
	} = useQuery({
		queryKey: ["swapKitModels"],
		queryFn: fetchSwapKitModels,
		enabled: isOpen,
		staleTime: 5 * 60 * 1000,
	});

	const kitModels = kitModelsData?.models ?? [];

	useEffect(() => {
		if (!kitModels.length) return;
		const exists = kitModels.some((m) => m.model_code === selectedModel);
		if (!selectedModel || !exists) {
			setSelectedModel(kitModels[0].model_code);
		}
	}, [kitModels, selectedModel]);

	if (!isOpen) return null;

	const matchedCurrentModel = currentKit
		? kitModels.find(
				(m) =>
					m.model_code.toUpperCase() ===
					currentKit.model.toUpperCase(),
			)
		: undefined;

	const handleKitKeyChange = (rawValue: string) => {
		const upper = rawValue.toUpperCase();
		setKitKeyInput(upper);

		const parts = upper.trim().split("-");
		if (parts.length >= 3 && parts[0] === "BEE" && parts[1] === "KIT") {
			const codeFromKey = parts[2];
			const matched = kitModels.find(
				(m) => m.model_code.toUpperCase() === codeFromKey,
			);
			if (matched) {
				setSelectedModel(matched.model_code);
			}
		}
	};

	const handleActivate = async (e: React.FormEvent) => {
		e.preventDefault();
		const key = kitKeyInput.trim().toUpperCase();
		if (!key) return;

		setIsSubmitting(true);
		setErrorMsg("");
		try {
			const res = await activateSwapKit(
				printerId,
				key,
				selectedModel || undefined,
				printerName,
			);
			showToast(
				res.message ||
					t(
						"kitActivationModal.activateSuccess",
						"Swap PEI Kit activated successfully!",
					),
				"success",
			);
			setKitKeyInput("");
			if (onSuccess) onSuccess();
			onClose();
		} catch (err: any) {
			setErrorMsg(
				err.message ||
					t(
						"kitActivationModal.activateFailed",
						"Unable to activate kit. Please check your key and try again.",
					),
			);
		} finally {
			setIsSubmitting(false);
		}
	};

	const handleDeactivate = async () => {
		if (
			!confirm(
				t(
					"kitActivationModal.confirmUnlink",
					'Are you sure you want to unlink the Kit Key from printer "{{printerName}}"? Once unlinked, this key will be released for another printer or resale.',
					{ printerName },
				),
			)
		) {
			return;
		}

		setIsSubmitting(true);
		setErrorMsg("");
		try {
			const res = await deactivateSwapKit(printerId);
			showToast(
				res.message ||
					t(
						"kitActivationModal.deactivateSuccess",
						"Kit Key unlinked successfully!",
					),
				"success",
			);
			if (onSuccess) onSuccess();
			onClose();
		} catch (err: any) {
			setErrorMsg(
				err.message ||
					t(
						"kitActivationModal.deactivateFailed",
						"Unable to unlink kit.",
					),
			);
		} finally {
			setIsSubmitting(false);
		}
	};

	return (
		<div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/75 backdrop-blur-sm animate-fade-in">
			<div className="relative w-full max-w-md bg-bambu-dark-secondary rounded-2xl border border-bambu-dark-tertiary shadow-2xl p-6 text-left space-y-5">
				{/* Close Button */}
				<button
					type="button"
					onClick={onClose}
					className="absolute top-4 right-4 p-1.5 rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary transition-colors"
				>
					<X className="w-5 h-5" />
				</button>

				{/* Header */}
				<div className="flex items-center gap-3">
					<div className="w-10 h-10 rounded-xl bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-400 shrink-0">
						<KeyRound className="w-5 h-5" />
					</div>
					<div>
						<h3 className="text-base font-bold text-white">
							{currentKit
								? t(
										"kitActivationModal.titleManage",
										"Manage Swap PEI Kit",
									)
								: t(
										"kitActivationModal.titleActivate",
										"Activate Swap PEI Kit",
									)}
						</h3>
						<p className="text-xs text-bambu-gray">
							{t("kitActivationModal.printerLabel", "Printer:")}{" "}
							<span className="font-semibold text-white">
								{printerName}
							</span>{" "}
							(ID #{printerId})
						</p>
					</div>
				</div>

				{/* Error Alert */}
				{errorMsg && (
					<div className="p-3 rounded-lg bg-red-500/15 border border-red-500/30 text-red-400 text-xs flex items-center gap-2">
						<AlertCircle className="w-4 h-4 shrink-0" />
						<span>{errorMsg}</span>
					</div>
				)}

				{/* View 1: Printer Already Has Active Kit */}
				{currentKit ? (
					<div className="space-y-4">
						<div className="p-4 rounded-xl bg-bambu-dark border border-bambu-green/30 space-y-3">
							<div className="flex items-center gap-2 text-bambu-green text-xs font-bold">
								<CheckCircle2 className="w-4 h-4" />
								<span>
									{t(
										"kitActivationModal.activeBanner",
										"Authentic hardware kit is active",
									)}
								</span>
							</div>
							<div className="space-y-1.5 text-xs">
								<div className="flex justify-between">
									<span className="text-bambu-gray">
										{t(
											"kitActivationModal.kitKeyLabel",
											"Kit Key:",
										)}
									</span>
									<span className="font-mono font-bold text-white tracking-wider">
										{currentKit.kit_key}
									</span>
								</div>
								<div className="flex justify-between">
									<span className="text-bambu-gray">
										{t(
											"kitActivationModal.modelLabel",
											"Printer Model:",
										)}
									</span>
									<span className="font-semibold text-amber-300">
										{matchedCurrentModel
											? formatKitModelLabel(
													matchedCurrentModel,
												)
											: currentKit.model}
									</span>
								</div>
								<div className="flex justify-between">
									<span className="text-bambu-gray">
										{t(
											"kitActivationModal.statusLabel",
											"Status:",
										)}
									</span>
									<span className="text-emerald-400 font-medium">
										{t(
											"kitActivationModal.statusLinked",
											"Linked",
										)}
									</span>
								</div>
							</div>
						</div>

						<p className="text-[11px] text-bambu-gray leading-relaxed">
							{t(
								"kitActivationModal.unlinkNotice",
								"This Kit Key belongs to your hardware. If you sell the printer, resell the kit, or want to move it to another printer, click Unlink below.",
							)}
						</p>

						<button
							type="button"
							onClick={handleDeactivate}
							disabled={isSubmitting}
							className="w-full py-2.5 px-4 rounded-xl bg-red-500/15 hover:bg-red-500/25 border border-red-500/30 text-red-400 font-bold text-xs flex items-center justify-center gap-2 transition-all disabled:opacity-50 cursor-pointer"
						>
							<Unlink className="w-4 h-4" />
							<span>
								{isSubmitting
									? t(
											"kitActivationModal.processing",
											"Processing...",
										)
									: t(
											"kitActivationModal.unlinkBtn",
											"Unlink Kit",
										)}
							</span>
						</button>
					</div>
				) : (
					/* View 2: Activate New Kit */
					<form onSubmit={handleActivate} className="space-y-4">
						<div className="space-y-1.5">
							<div className="flex items-center justify-between">
								<label className="text-xs font-medium text-bambu-gray">
									{t(
										"kitActivationModal.compatibleModelLabel",
										"Compatible Printer Model",
									)}
								</label>
								<button
									type="button"
									onClick={() => refetchModels()}
									disabled={isFetchingModels}
									title={t(
										"kitActivationModal.refreshModelsTooltip",
										"Reload model list from BeE STEM Solutions",
									)}
									className="inline-flex items-center gap-1 text-[11px] text-bambu-gray hover:text-amber-400 transition-colors disabled:opacity-50 cursor-pointer"
								>
									<RefreshCw
										className={`w-3 h-3 ${isFetchingModels ? "animate-spin" : ""}`}
									/>
									<span>
										{t(
											"kitActivationModal.refreshBtn",
											"Refresh",
										)}
									</span>
								</button>
							</div>
							<select
								value={selectedModel}
								onChange={(e) =>
									setSelectedModel(e.target.value)
								}
								disabled={
									isLoadingModels || kitModels.length === 0
								}
								className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-xl text-xs text-white focus:outline-none focus:border-amber-400 disabled:opacity-60"
							>
								{isLoadingModels ? (
									<option value="">
										{t(
											"kitActivationModal.loadingModels",
											"Loading compatible models...",
										)}
									</option>
								) : kitModels.length === 0 ? (
									<option value="">
										{t(
											"kitActivationModal.noModelsAvailable",
											"No Swap Kit models available",
										)}
									</option>
								) : (
									kitModels.map((item) => (
										<option
											key={item.model_code}
											value={item.model_code}
										>
											{formatKitModelLabel(item)}
										</option>
									))
								)}
							</select>
						</div>

						<div className="space-y-1.5">
							<label className="text-xs font-medium text-bambu-gray">
								{t(
									"kitActivationModal.kitKeyInputLabel",
									"Kit Key (Label attached to the PEI swap part)",
								)}
							</label>
							<input
								type="text"
								value={kitKeyInput}
								onChange={(e) =>
									handleKitKeyChange(e.target.value)
								}
								placeholder={`BEE-KIT-${selectedModel || "A1"}-XXXXXX`}
								className="w-full px-3.5 py-2.5 bg-bambu-dark border border-bambu-dark-tertiary rounded-xl text-xs font-mono tracking-wider text-white uppercase placeholder-bambu-gray/50 focus:outline-none focus:border-amber-400"
								required
							/>
						</div>

						<p className="text-[11px] text-bambu-gray leading-relaxed">
							{t(
								"kitActivationModal.lifetimeNotice",
								"Each authentic hardware kit includes 1 lifetime key for that printer. No monthly subscription fees.",
							)}
						</p>

						<button
							type="submit"
							disabled={isSubmitting || !kitKeyInput.trim()}
							className="w-full py-2.5 px-4 rounded-xl bg-gradient-to-r from-amber-500 to-amber-400 hover:from-amber-400 hover:to-amber-300 text-black font-extrabold text-xs shadow-md transition-all disabled:opacity-50 flex items-center justify-center gap-2 cursor-pointer"
						>
							{isSubmitting ? (
								<RefreshCw className="w-4 h-4 animate-spin" />
							) : (
								<KeyRound className="w-4 h-4" />
							)}
							<span>
								{isSubmitting
									? t(
											"kitActivationModal.verifying",
											"Verifying...",
										)
									: t(
											"kitActivationModal.activateBtn",
											"Activate Auto Swap PEI",
										)}
							</span>
						</button>

						<div className="text-center pt-1">
							<a
								href="https://beestemsolutions.com.vn"
								target="_blank"
								rel="noopener noreferrer"
								className="inline-flex items-center gap-1 text-[11px] text-bambu-gray hover:text-amber-400 transition-colors"
							>
								<span>
									{t(
										"kitActivationModal.buyKitLink",
										"Don't have a kit yet? Order an authentic hardware kit at BeE STEM Solutions",
									)}
								</span>
								<ExternalLink className="w-3 h-3" />
							</a>
						</div>
					</form>
				)}
			</div>
		</div>
	);
}
