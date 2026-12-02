# Resume one failed U250 job from its completed synth_1 checkpoint. Invoke:
# vivado -mode batch -source this_file -tclargs <isolated job build directory>
set root_dir [file normalize [lindex $argv 0]]
if {$root_dir eq "" || ![file exists ${root_dir}/vivado_proj/firesim.xpr]} {
  error "Existing U250 Vivado project required"
}
set vivado_version [version -short]
if {$vivado_version ne "2023.1"} { error "Expected Vivado 2023.1" }
set top_level_name overall_fpga_top
set rpt_dir ${root_dir}/vivado_proj/reports
set jobs 12
source ${root_dir}/scripts/utils.tcl
source ${root_dir}/scripts/strategies/strategy_CONGESTION.tcl
open_project ${root_dir}/vivado_proj/firesim.xpr
if {![string match "*Complete*" [get_property STATUS [get_runs synth_1]]]} {
  error "synth_1 is not complete; refusing implementation-only resume"
}
source ${root_dir}/scripts/implementation.tcl
source ${root_dir}/scripts/post_impl.tcl
puts "ATLAS_U250_RESUME_DONE root=$root_dir"
exit 0
