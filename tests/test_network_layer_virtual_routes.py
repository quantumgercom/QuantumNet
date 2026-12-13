import random
import unittest

from quantumnet.runtime import Clock
from quantumnet.topology import Network


class TestNetworkLayerVirtualRoutes(unittest.TestCase):
    def _build_line_network(self, num_nodes: int) -> tuple[Clock, Network]:
        random.seed(42)
        clock = Clock()
        net = Network(clock=clock)
        net.config.topology.name = "Line"
        net.config.topology.args = [num_nodes]
        net.config.probability.epr_create_min = 1.0
        net.config.decoherence.per_timeslot = 1.0
        net.set_ready_topology()
        return clock, net

    def test_swapping_marks_created_channels_as_virtual(self):
        clock, net = self._build_line_network(4)
        result = {}
        net.networklayer.entanglement_swapping(
            0, 3, on_complete=lambda **kw: result.update(kw)
        )
        clock.run()

        self.assertTrue(result.get("success"))
        self.assertTrue(net.graph.edges[0, 2].get("virtual", False))
        self.assertTrue(net.graph.edges[0, 3].get("virtual", False))
        self.assertEqual(len(net.get_eprs_from_edge(0, 2)), 0)
        self.assertEqual(len(net.get_eprs_from_edge(0, 3)), 1)

        # Physical edges must remain non-virtual
        for u, v in [(0, 1), (1, 2), (2, 3)]:
            self.assertFalse(net.graph.edges[u, v].get("virtual", False))

    def test_swapping_does_not_mark_existing_physical_edge_as_virtual(self):
        clock, net = self._build_line_network(3)
        # Add a physical shortcut edge (0, 2) without virtual=True
        net.graph.add_edge(0, 2, eprs=[])
        result = {}
        net.networklayer._do_one_swap(
            [0, 1, 2], 0, 2, on_complete=lambda **kw: result.update(kw)
        )
        clock.run()

        self.assertTrue(result.get("success"))
        self.assertFalse(net.graph.edges[0, 2].get("virtual", False))
        self.assertEqual(len(net.get_eprs_from_edge(0, 2)), 1)

    def test_nepr_measure_cleans_consumed_eprs_from_virtual_channel(self):
        clock, net = self._build_line_network(4)
        events = []
        clock.on("route_found", lambda _c, **kw: events.append(("route_found", kw)))
        clock.on(
            "entanglement_swapping_complete",
            lambda _c, **kw: events.append(("swap", kw)),
        )

        result = {}
        net.application_layer.nepr_protocol(
            0, 3, 2, high_fidelity=False, on_complete=lambda **kw: result.update(kw)
        )
        clock.run()

        self.assertTrue(result.get("success"))
        self.assertEqual(len(result.get("measurements", [])), 2)

        # Both pairs must use the 3-hop physical route and perform swapping
        route_events = [kw for kind, kw in events if kind == "route_found"]
        swap_events = [kw for kind, kw in events if kind == "swap"]
        self.assertEqual(len(route_events), 2)
        self.assertTrue(all(ev["route_len"] == 3 for ev in route_events))
        self.assertEqual(len(swap_events), 2)

        # Consumed virtual EPRs must be removed, leaving virtual channels empty
        self.assertTrue(net.graph.edges[0, 3].get("virtual", False))
        self.assertEqual(net.get_eprs_from_edge(0, 3), [])
        self.assertEqual(net.get_eprs_from_edge(0, 2), [])

    def test_purification_consumes_eprs_on_virtual_channel(self):
        clock, net = self._build_line_network(4)

        # Create 2 virtual EPR pairs on (0, 3) via swapping
        for _ in range(2):
            res = {}
            net.networklayer.entanglement_swapping(
                0, 3, on_complete=lambda **kw: res.update(kw)
            )
            clock.run()
            self.assertTrue(res.get("success"))

        self.assertEqual(len(net.get_eprs_from_edge(0, 3)), 2)

        purif_res = {}
        net.linklayer.purification(
            0, 3, on_complete=lambda **kw: purif_res.update(kw)
        )
        clock.run()

        self.assertTrue(purif_res.get("success"))
        self.assertTrue(net.graph.edges[0, 3].get("virtual", False))
        self.assertEqual(len(net.get_eprs_from_edge(0, 3)), 1)

    def test_physical_and_virtual_route_separation(self):
        clock, net = self._build_line_network(5)

        # Establish a virtual EPR between 1 and 3 (leaves (1, 3) with 1 EPR)
        swap_res = {}
        net.networklayer.entanglement_swapping(
            1, 3, on_complete=lambda **kw: swap_res.update(kw)
        )
        clock.run()
        self.assertTrue(swap_res.get("success"))
        self.assertTrue(net.graph.edges[1, 3].get("virtual", False))
        self.assertEqual(len(net.get_eprs_from_edge(1, 3)), 1)

        # Physical route must ignore virtual channel (1, 3)
        self.assertEqual(
            net.networklayer.short_route_physical(1, 3, require_eprs=False),
            [1, 2, 3],
        )
        self.assertEqual(
            net.networklayer.short_route_physical(1, 3, require_eprs=True),
            [1, 2, 3],
        )
        self.assertEqual(
            net.networklayer.short_route_physical(0, 4, require_eprs=True),
            [0, 1, 2, 3, 4],
        )

        # Virtual-aware route must reuse virtual channel (1, 3) directly and in composition
        self.assertEqual(net.networklayer.short_route_virtual(1, 3), [1, 3])
        self.assertEqual(net.networklayer.short_route_virtual(0, 4), [0, 1, 3, 4])
        self.assertEqual(net.networklayer.short_route_valid(0, 4), [0, 1, 3, 4])
        self.assertEqual(
            net.networklayer.short_route_valid(0, 4, include_virtual=False),
            [0, 1, 2, 3, 4],
        )

        # Once virtual EPR on (1, 3) is consumed, virtual route must fall back to physical path
        net.get_eprs_from_edge(1, 3).clear()
        self.assertEqual(net.networklayer.short_route_virtual(1, 3), [1, 2, 3])
        self.assertEqual(net.networklayer.short_route_virtual(0, 4), [0, 1, 2, 3, 4])

    def test_request_entanglement_ignores_existing_virtual_channel(self):
        clock, net = self._build_line_network(4)

        # Create 1st end-to-end pair via request_entanglement (creates virtual edge (0, 3))
        res1 = {}
        net.networklayer.request_entanglement(
            0, 3, high_fidelity=False, on_complete=lambda **kw: res1.update(kw)
        )
        clock.run()
        self.assertTrue(res1.get("success"))
        self.assertTrue(net.graph.edges[0, 3].get("virtual", False))
        self.assertEqual(len(net.get_eprs_from_edge(0, 3)), 1)

        # Request 2nd pair: must still use physical route [0, 1, 2, 3] and swap
        events = []
        clock.on("route_found", lambda _c, **kw: events.append(("route_found", kw)))
        clock.on(
            "entanglement_swapping_complete",
            lambda _c, **kw: events.append(("swap", kw)),
        )
        res2 = {}
        net.networklayer.request_entanglement(
            0, 3, high_fidelity=False, on_complete=lambda **kw: res2.update(kw)
        )
        clock.run()

        self.assertTrue(res2.get("success"))
        self.assertEqual(len(net.get_eprs_from_edge(0, 3)), 2)
        self.assertEqual(
            [kw["route_len"] for kind, kw in events if kind == "route_found"],
            [3],
        )
        self.assertEqual(len([1 for kind, _ in events if kind == "swap"]), 1)


if __name__ == "__main__":
    unittest.main()
