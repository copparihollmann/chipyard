# FireSim U250 implementation flow for the pinned Vivado 2023.1 installation.
# This replaces only the run-property setup in the pinned implementation.tcl:
# use the actual ARGS property names and omit empty directives. The synthesis
# checkpoint, strategies, placement, routing and timing gates stay unchanged.

set impl_run [get_runs impl_1]
reset_runs ${impl_run}

set impl_properties [list \
  STEPS.OPT_DESIGN.IS_ENABLED $opt \
  STEPS.PHYS_OPT_DESIGN.IS_ENABLED $phys_opt \
  STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED $route_phys_opt]
foreach {property value} [list \
  STEPS.OPT_DESIGN.ARGS.DIRECTIVE $opt_directive \
  {STEPS.OPT_DESIGN.ARGS.MORE OPTIONS} $opt_options \
  STEPS.PLACE_DESIGN.ARGS.DIRECTIVE $place_directive \
  {STEPS.PLACE_DESIGN.ARGS.MORE OPTIONS} $place_options \
  STEPS.PHYS_OPT_DESIGN.ARGS.DIRECTIVE $phys_directive \
  {STEPS.PHYS_OPT_DESIGN.ARGS.MORE OPTIONS} $phys_options \
  STEPS.ROUTE_DESIGN.ARGS.DIRECTIVE $route_directive \
  {STEPS.ROUTE_DESIGN.ARGS.MORE OPTIONS} $route_options \
  STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.DIRECTIVE $post_phys_directive \
  {STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.MORE OPTIONS} $post_phys_options] {
  if {$value ne ""} {lappend impl_properties $property $value}
}
set_property -dict $impl_properties ${impl_run}

if {$route_phys_opt} {
  set run_to_step {phys_opt_design (Post-Route)}
} else {
  set run_to_step route_design
}
launch_runs ${impl_run} -to_step ${run_to_step} -jobs ${jobs}
wait_on_run ${impl_run}
check_progress ${impl_run} "first normal implementation failed"

set WNS [get_property STATS.WNS ${impl_run}]
set WHS [get_property STATS.WHS ${impl_run}]

if {$WNS < 0 || $WHS < 0} {
  check_file_exists [set sourceFile ${root_dir}/scripts/implementation_idr_ml/${vivado_version}.tcl]
  source $sourceFile
}

if {$WNS < 0 || $WHS < 0} {
  puts "ERROR: did not meet timing!"
  exit 1
}

puts "INFO: generate bitstream"
launch_runs ${impl_run} -to_step write_bitstream -jobs ${jobs}
wait_on_run ${impl_run}
check_progress ${impl_run} "bitstream generation failed"
