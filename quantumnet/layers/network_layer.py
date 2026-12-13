import networkx as nx
from ..topology import Host
from ..utils import Logger
from ..quantum import Epr
from random import uniform

class NetworkLayer:
    def __init__(self, context, physical_layer, link_layer):
        """
        Initialize the network layer.

        Args:
            context (NetworkContext): Shared network context.
            physical_layer (PhysicalLayer): Physical layer.
            link_layer (LinkLayer): Link layer.
        """
        self._context = context
        self._physical_layer = physical_layer
        self._link_layer = link_layer
        self.logger = Logger.get_instance()

    def __str__(self):
        """ Return the string representation of the network layer.

        Returns:
            str: String representation of the network layer."""
        return 'Network Layer'

    def _is_virtual_edge(self, u: int, v: int) -> bool:
        """Return True if the edge (u, v) is marked as a virtual channel."""
        return bool(self._context.graph.edges[u, v].get('virtual', False))

    def _physical_graph_view(self):
        """Return a graph view containing only physical links (ignoring virtual channels)."""
        return nx.subgraph_view(
            self._context.graph,
            filter_edge=lambda u, v: not self._is_virtual_edge(u, v),
        )

    def _virtual_graph_view(self):
        """Return a graph view containing physical links and virtual channels with available EPRs."""
        return nx.subgraph_view(
            self._context.graph,
            filter_edge=lambda u, v: (
                not self._is_virtual_edge(u, v)
                or len(self._context.get_eprs_from_edge(u, v)) > 0
            ),
        )

    def _validate_endpoints(self, alice: int, bob: int) -> bool:
        """Validate that both endpoint host IDs are non-None and exist in the graph."""
        if alice is None or bob is None:
            self.logger.log('Invalid host IDs provided.')
            return False

        if not self._context.graph.has_node(alice) or not self._context.graph.has_node(bob):
            self.logger.log(f'One of the nodes ({alice} or {bob}) does not exist in the graph.')
            return False

        return True

    def _find_shortest_valid_route(self, alice: int, bob: int, graph) -> list | None:
        """Find the shortest path in *graph* where every hop has at least one EPR pair."""
        self._context.clock.emit('route_lookup', alice=alice, bob=bob)
        self.logger.log(f'Timeslot {self._context.clock.now}: Looking for valid route between {alice} and {bob}.')

        if not self._validate_endpoints(alice, bob):
            return None

        try:
            all_shortest_paths = list(nx.all_shortest_paths(graph, alice, bob))
        except nx.NetworkXNoPath:
            self.logger.log(f'No route found between {alice} and {bob}')
            return None

        for path in all_shortest_paths:
            valid_path = True
            for i in range(len(path) - 1):
                node = path[i]
                next_node = path[i + 1]
                if len(self._context.get_eprs_from_edge(node, next_node)) < 1:
                    self.logger.log(f'No EPR pairs between {node} and {next_node} in route {path}')
                    valid_path = False
                    break

            if valid_path:
                self.logger.log(f'Valid route found: {path}')
                self._context.clock.emit(
                    'route_found', alice=alice, bob=bob, route_len=len(path) - 1
                )
                return path

        self.logger.log('No valid route found.')
        return None

    def short_route_physical(self, alice: int, bob: int, require_eprs: bool = True) -> list | None:
        """
        Choose the shortest route considering only physical links (ignoring virtual channels).

        Args:
            alice (int): Source host ID.
            bob (int): Destination host ID.
            require_eprs (bool): If True, require at least one EPR pair on every hop.

        Returns:
            list or None: Shortest physical route or None if no route exists.
        """
        physical_graph = self._physical_graph_view()
        if require_eprs:
            return self._find_shortest_valid_route(alice, bob, physical_graph)

        if not self._validate_endpoints(alice, bob):
            return None

        try:
            route = list(nx.shortest_path(physical_graph, alice, bob))
        except nx.NetworkXNoPath:
            self.logger.log(f'No path between {alice} and {bob}.')
            return None

        if len(route) < 2:
            self.logger.log(f'Invalid route between {alice} and {bob}.')
            return None

        return route

    def short_route_virtual(self, alice: int, bob: int) -> list | None:
        """
        Choose the shortest valid route considering physical links and virtual channels
        that currently hold available EPR pairs.

        Args:
            alice (int): Source host ID.
            bob (int): Destination host ID.

        Returns:
            list or None: Shortest valid route or None if no valid route exists.
        """
        return self._find_shortest_valid_route(alice, bob, self._virtual_graph_view())

    def short_route_valid(self, alice: int, bob: int, include_virtual: bool = True) -> list | None:
        """
        Choose the best route between two hosts with additional criteria.

        Args:
            alice (int): Source host ID.
            bob (int): Destination host ID.
            include_virtual (bool): If True (default), include virtual channels with
                available EPR pairs. If False, consider only physical links.

        Returns:
            list or None: List with the best route between hosts or None if no valid route exists.
        """
        if include_virtual:
            return self.short_route_virtual(alice, bob)
        return self.short_route_physical(alice, bob, require_eprs=True)

    def entanglement_swapping(self, alice: int = None, bob: int = None, on_complete=None):
        """
        Schedule entanglement swapping across the shortest valid route. Fire-and-forget.

        Result communicated via:
          - 'entanglement_swapping_complete' event on success
          - on_complete(success=True/False) callback if provided

        Args:
            alice (int, optional): Source host ID.
            bob (int, optional): Destination host ID.
            on_complete: Optional callback(success=bool).
        """
        route = self.short_route_physical(alice, bob, require_eprs=True)

        if route is None or len(route) < 2:
            self.logger.log('Could not determine a valid route.')
            if on_complete is not None:
                on_complete(success=False)
            return

        alice = route[0]
        bob = route[-1]
        self._swap_next(route, alice, bob, on_complete)

    def _swap_next(self, route, alice, bob, on_complete):
        """Schedule the next swap step, or finish if route is done."""
        if len(route) <= 1:
            self._context.clock.emit('entanglement_swapping_complete',
                                      alice=alice, bob=bob)
            self.logger.log(f'Entanglement Swapping completed successfully between {alice} and {bob}')
            if on_complete is not None:
                on_complete(success=True)
            return

        cost = self._context.config.costs.swapping
        self._context.clock.schedule(
            cost, self._do_one_swap,
            route=route, alice=alice, bob=bob, on_complete=on_complete
        )

    def _do_one_swap(self, route, alice, bob, on_complete):
        """Execute one entanglement swap at the scheduled timeslot."""
        self.logger.log(f'Timeslot {self._context.clock.now}: Performing Entanglement Swapping.')

        node1 = route[0]
        node2 = route[1]
        node3 = route[2] if len(route) > 2 else None

        if not self._context.graph.has_edge(node1, node2):
            self.logger.log(f'Channel between {node1}-{node2} does not exist')
            if on_complete is not None:
                on_complete(success=False)
            return

        eprs_edge1 = self._context.get_eprs_from_edge(node1, node2)
        if not eprs_edge1:
            self.logger.log(f'Not enough EPR pairs between {node1}-{node2}')
            if on_complete is not None:
                on_complete(success=False)
            return
        epr1 = max(eprs_edge1, key=lambda e: e.current_fidelity)

        if node3 is not None:
            if not self._context.graph.has_edge(node2, node3):
                self.logger.log(f'Channel between {node2}-{node3} does not exist')
                if on_complete is not None:
                    on_complete(success=False)
                return

            eprs_edge2 = self._context.get_eprs_from_edge(node2, node3)
            if not eprs_edge2:
                self.logger.log(f'Not enough EPR pairs between {node2}-{node3}')
                if on_complete is not None:
                    on_complete(success=False)
                return
            epr2 = max(eprs_edge2, key=lambda e: e.current_fidelity)

            fidelity1 = epr1.current_fidelity
            fidelity2 = epr2.current_fidelity

            success_prob = fidelity1 * fidelity2

            if uniform(0, 1) > success_prob:
                self.logger.log(f'Entanglement Swapping failed between {node1}-{node2} and {node2}-{node3}')
                if on_complete is not None:
                    on_complete(success=False)
                return

            new_fidelity = fidelity1 * fidelity2
            epr_virtual = Epr(
                (node1, node3), new_fidelity,
                clock=self._context.clock,
                decoherence_rate=self._context.config.decoherence.per_timeslot
            )

            if not self._context.graph.has_edge(node1, node3):
                self._context.graph.add_edge(node1, node3, eprs=[], virtual=True)

            self._physical_layer.add_epr_to_channel(epr_virtual, (node1, node3))
            self._physical_layer.remove_epr_from_channel(epr1, (node1, node2))
            self._physical_layer.remove_epr_from_channel(epr2, (node2, node3))

            self.logger.log(f'{self.__class__.__name__}: 1 EPR used')

            route.pop(1)
        else:
            route.pop(1)

        # Continue to next swap
        self._swap_next(route, alice, bob, on_complete)

    def request_entanglement(self, alice, bob, high_fidelity=True, on_complete=None):
        """
        Establish one end-to-end entangled pair between alice and bob. Fire-and-forget.

        For adjacent nodes, delegates a single request to the link layer.
        For non-adjacent nodes, creates EPR pairs on each hop via the link layer,
        then performs entanglement swapping to produce an end-to-end pair.

        Result communicated via on_complete(success=bool) callback if provided.

        Args:
            alice (int): Source host ID.
            bob (int): Destination host ID.
            high_fidelity (bool): If True (default), only accept EPR pairs above the
                fidelity threshold and attempt purification on failure. If False,
                accept any successfully created EPR pair regardless of fidelity.
            on_complete: Optional callback(success=bool).
        """
        route = self.short_route_physical(alice, bob, require_eprs=False)

        if route is None:
            if on_complete is not None:
                on_complete(success=False)
            return

        self.logger.log(f'Requesting entanglement between {alice} and {bob} along route {route}.')
        self._create_eprs_along_route(route, 0, alice, bob, high_fidelity, on_complete)

    def _create_eprs_along_route(self, route, hop_index, alice, bob, high_fidelity, on_complete):
        """Create an EPR pair on the next hop of the route, then continue or swap."""
        if hop_index >= len(route) - 1:
            # All hops covered
            if len(route) > 2:
                # Multi-hop: entanglement swapping to get end-to-end pair
                self.entanglement_swapping(alice, bob, on_complete=on_complete)
            else:
                # Single hop: EPR pair already on the edge
                if on_complete is not None:
                    on_complete(success=True)
            return

        node1 = route[hop_index]
        node2 = route[hop_index + 1]

        def on_link_done(success):
            if success:
                self._create_eprs_along_route(route, hop_index + 1, alice, bob, high_fidelity, on_complete)
            else:
                self.logger.log(f'Failed to create EPR pair between {node1} and {node2}.')
                if on_complete is not None:
                    on_complete(success=False)

        self._link_layer.request(node1, node2, high_fidelity=high_fidelity, on_complete=on_link_done)
