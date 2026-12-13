-- Optional default for the pairing service's address, as this device reaches it, for example
-- "http://192.168.1.10:30383". Leave it empty: the plugin asks on first use and keeps the answer in
-- KOReader's settings (also under Tools → Pair with Grimmory → Pairing service address), which an
-- update of this folder doesn't touch. A value here is only used while nothing has been entered.
return {
    server = "",
}
