# Load the openTPU YPCB-00338 bitstream over JTAG into volatile memory.
#
# Same hardware sequence as projects/hft/program.tcl (verified on this board):
# the Inspur CPLD sits before the FPGA on the chain, so the target is opened
# explicitly and the device is selected by part.
#
# Never writes flash, eFUSE or BBRAM.
#
# Usage:
#   vivado -mode batch -nojournal -notrace -source program_board.tcl
#   vivado -mode batch -nojournal -notrace -source program_board.tcl -tclargs path/to/otpu.bit

set here [file dirname [file normalize [info script]]]
if {[llength $argv] > 0} {
    set bitstream [lindex $argv 0]
} else {
    set bitstream [file join $here external openTPU build vivado otpu.bit]
}
if {![file isfile $bitstream]} {
    error "Missing bitstream $bitstream. Run build_board.sh first."
}

open_hw_manager
connect_hw_server
set targets [get_hw_targets -quiet]
if {[llength $targets] != 1} {
    error "Expected one JTAG target, found [llength $targets]"
}
set target [lindex $targets 0]
puts "JTAG_FREQUENCY=[get_property PARAM.FREQUENCY $target]"
open_hw_target $target

set devices [get_hw_devices -quiet xc7k480t*]
if {[llength $devices] != 1} {
    error "Expected one XC7K480T on the JTAG chain, found [llength $devices]"
}
set device [lindex $devices 0]
puts "PROGRAMMING=[file tail $bitstream] DEVICE=$device SIZE=[file size $bitstream]"
set_property PROGRAM.FILE $bitstream $device
set result [catch {program_hw_devices $device} message options]

set done [get_property REGISTER.CONFIG_STATUS.BIT14_DONE_PIN $device]
set eos  [get_property {REGISTER.CONFIG_STATUS.BIT04_END_OF_STARTUP_(EOS)_STATUS} $device]
set crc  [get_property REGISTER.CONFIG_STATUS.BIT00_CRC_ERROR $device]
puts "SUMMARY DONE=$done EOS=$eos CRC_ERROR=$crc"
puts "COR0=[get_property REGISTER.COR0 $device]"
close_hw_manager

if {$result} {
    error "program_hw_devices failed: $message"
}
if {$done ne "1" || $eos ne "1"} {
    error "FPGA startup incomplete (DONE=$done, EOS=$eos)"
}
puts "openTPU image configured. The card must be warm-rebooted (or rescanned) to enumerate."
