/**
 * Regression tests for Swap PEI Kit Key binding enforcement in PrintersPage UI.
 *
 * Ensures that even if a printer has legacy `auto_swap: true` stored in the DB,
 * the "Swap PEI" action button is NOT displayed unless an active Swap Kit Key
 * is bound for that printer in `/api/v1/pro/peripherals`.
 */

import { describe, it, expect, beforeEach } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { render } from "../utils";
import { PrintersPage } from "../../pages/PrintersPage";
import { server } from "../mocks/server";

const mockA1Printer = {
	id: 2,
	name: "A1-4",
	ip_address: "192.168.1.30",
	serial_number: "039299641000061",
	access_code: "12345678",
	model: "A1",
	is_active: true,
	nozzle_diameter: 0.4,
	nozzle_type: "hardened_steel",
	location: "Farm",
	auto_archive: true,
	auto_swap: true,
	created_at: "2024-01-01T00:00:00Z",
	updated_at: "2024-01-01T00:00:00Z",
};

const mockIdleStatus = {
	connected: true,
	state: "IDLE",
	progress: 0,
	layer_num: 0,
	total_layers: 0,
	temperatures: { nozzle: 25, bed: 25, chamber: 25 },
	remaining_time: 0,
	filename: null,
	wifi_signal: -50,
	vt_tray: [],
	speed_level: 2,
};

describe("PrintersPage - Swap PEI Kit Binding UI Guard", () => {
	beforeEach(() => {
		server.use(
			http.get("/api/v1/printers/", () =>
				HttpResponse.json([mockA1Printer]),
			),
			http.get("/api/v1/printers/2/status", () =>
				HttpResponse.json(mockIdleStatus),
			),
			http.get("/api/v1/printers/2/maintenance", () =>
				HttpResponse.json([]),
			),
			http.get("/api/v1/smart-plugs/", () => HttpResponse.json([])),
			http.get("/api/v1/settings/", () => HttpResponse.json({})),
		);
	});

	it("hides Swap PEI button on printer card when printer has auto_swap=true but NO bound Swap Kit Key", async () => {
		server.use(
			http.get("/api/v1/pro/peripherals", () =>
				HttpResponse.json({ swap_kits: [], ai_assistants: [] }),
			),
		);

		render(<PrintersPage />);

		await waitFor(() => {
			expect(screen.getByText("A1-4")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("button", { name: /Swap PEI/i }),
		).not.toBeInTheDocument();
	});

	it("shows Swap PEI button on printer card when printer has auto_swap=true AND an active bound Swap Kit Key", async () => {
		server.use(
			http.get("/api/v1/pro/peripherals", () =>
				HttpResponse.json({
					swap_kits: [
						{
							kit_key: "BEE-KIT-A1-ABC123",
							model: "A1",
							target_printer_id: 2,
							activated_at: 1700000000,
							status: "active",
						},
					],
					ai_assistants: [],
				}),
			),
		);

		render(<PrintersPage />);

		await waitFor(() => {
			expect(
				screen.getByRole("button", { name: /Swap PEI/i }),
			).toBeInTheDocument();
		});
	});
});
